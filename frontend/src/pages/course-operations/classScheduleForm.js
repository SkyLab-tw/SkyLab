import i18n from "../../i18n";

function localDate(date) {
  const value = new Date(date);
  value.setMinutes(value.getMinutes() - value.getTimezoneOffset());
  return value.toISOString().slice(0, 10);
}

/** 加幾個月；目標月份沒有這一天時停在該月最後一天（10/31 + 4 個月 → 2/28，不會溢位到 3 月） */
function addMonthsClamped(date, months) {
  const result = new Date(date);
  const day = result.getDate();
  result.setDate(1);
  result.setMonth(result.getMonth() + months);
  const lastDay = new Date(result.getFullYear(), result.getMonth() + 1, 0).getDate();
  result.setDate(Math.min(day, lastDay));
  return result;
}

/** 民國學年度學期：學年度從 8/1 開始，8～1 月是第一學期、2～7 月是第二學期 */
export function rocTermOf(date) {
  const month = date.getMonth() + 1;
  const academicYear = month >= 8 ? date.getFullYear() : date.getFullYear() - 1;
  const semester = month >= 8 || month === 1 ? 1 : 2;
  return `${academicYear - 1911}-${semester}`;
}

/** 一週最多幾個時段（後端 app/domain/class_schedule.py 的 MAX_SLOTS，改一邊要改另一邊） */
export const MAX_SLOTS = 7;

/** 課程期間最多幾週（後端 class_lifecycle_service 的 MAX_CLASS_WEEKS，改一邊要改另一邊） */
export const MAX_CLASS_WEEKS = 104;

/** 後端的時段（snake_case、時間帶秒）→ 表單用的時段；key 給清單當穩定的 React key */
function formSlot(slot) {
  return {
    key: String(slot.id),
    id: String(slot.id),
    weekday: Number(slot.weekday),
    startTime: String(slot.start_time ?? "").slice(0, 5),
    endTime: String(slot.end_time ?? "").slice(0, 5),
  };
}

/**
 * 班級課表表單。一週上幾次就有幾個時段（slots），各時段的時間可以不同；
 * 新班級預設一個時段，在開始日（下週一）那天。
 */
export function createClassScheduleForm(item = null, today = new Date()) {
  const start = new Date(today);
  start.setDate(start.getDate() + ((8 - start.getDay()) % 7));
  const end = addMonthsClamped(start, 4);
  const savedSlots = item?.schedule_slots ?? [];

  return {
    name: item?.name ?? "",
    term: item?.term ?? rocTermOf(start),
    location: item?.location ?? "",
    startDate: item?.startDate ?? item?.start_date ?? localDate(start),
    endDate: item?.endDate ?? item?.end_date ?? localDate(end),
    slots: savedSlots.length
      ? savedSlots.map(formSlot)
      : [{ key: "new-1", id: null, weekday: (start.getDay() + 6) % 7, startTime: "13:10", endTime: "16:00" }],
    bootLeadMinutes: item?.bootLeadMinutes ?? item?.boot_lead_minutes ?? 10,
    shutdownGraceMinutes:
      item?.shutdownGraceMinutes ?? item?.shutdown_grace_minutes ?? 30,
  };
}

/** 多一個時段：排在下一個還沒有課的星期幾，時間先照最後一個時段 */
export function addSlot(form) {
  if (form.slots.length >= MAX_SLOTS) return form;
  const last = form.slots.at(-1);
  const taken = new Set(form.slots.map((slot) => Number(slot.weekday)));
  let weekday = (Number(last.weekday) + 1) % 7;
  for (let step = 0; step < 7 && taken.has(weekday); step += 1) weekday = (weekday + 1) % 7;
  const keys = new Set(form.slots.map((slot) => slot.key));
  let number = 1;
  while (keys.has(`new-${number}`)) number += 1;
  return {
    ...form,
    slots: [...form.slots, { key: `new-${number}`, id: null, weekday, startTime: last.startTime, endTime: last.endTime }],
  };
}

/** 拿掉一個時段；至少要留一個 */
export function removeSlot(form, key) {
  if (form.slots.length <= 1) return form;
  return { ...form, slots: form.slots.filter((slot) => slot.key !== key) };
}

export function updateSlot(form, key, patch) {
  return { ...form, slots: form.slots.map((slot) => (slot.key === key ? { ...slot, ...patch } : slot)) };
}

/** "2026-09-07" → 當天 UTC 零時的毫秒數；不是日期回 NaN */
function dayStamp(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value ?? ""));
  return match ? Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])) : Number.NaN;
}

const DAY_MS = 86_400_000;

/** 期間內共幾次上課：每個時段在開始日到結束日（含頭尾）之間出現幾次的總和 */
export function countMeetings(form) {
  const first = dayStamp(form.startDate);
  const last = dayStamp(form.endDate);
  if (Number.isNaN(first) || Number.isNaN(last) || last < first) return 0;
  const days = Math.round((last - first) / DAY_MS) + 1;
  // 週一是 0（後端的 weekday 也是）
  const firstWeekday = (new Date(first).getUTCDay() + 6) % 7;
  return form.slots.reduce((total, slot) => {
    const offset = (Number(slot.weekday) - firstWeekday + 7) % 7;
    return total + (offset < days ? Math.floor((days - 1 - offset) / 7) + 1 : 0);
  }, 0);
}

/**
 * 期間是不是超過後端的上限：結束日離開始日超過 104 週就算；另外週次是從
 * 第一次上課那週的週一算起（後端 week_one_monday），第一次上課落在開始日
 * 之後幾天時，期間還不到 728 天也可能落進第 105 週，兩種都要擋。
 */
function scheduleTooLong(first, last, slots) {
  if ((last - first) / DAY_MS > MAX_CLASS_WEEKS * 7) return true;
  const days = Math.round((last - first) / DAY_MS) + 1;
  const firstWeekday = (new Date(first).getUTCDay() + 6) % 7;
  let firstOffset = null;
  for (const slot of slots) {
    const offset = (Number(slot.weekday) - firstWeekday + 7) % 7;
    if (offset < days && (firstOffset === null || offset < firstOffset)) firstOffset = offset;
  }
  if (firstOffset === null) return false;
  const firstMeeting = first + firstOffset * DAY_MS;
  const weekOneMonday = firstMeeting - ((new Date(firstMeeting).getUTCDay() + 6) % 7) * DAY_MS;
  return Math.floor((last - weekOneMonday) / DAY_MS / 7) + 1 > MAX_CLASS_WEEKS;
}

/**
 * 課表是不是已經結束了：結束日當天最晚的下課時間已過（後端 class_end_at
 * 取所有時段裡最晚的下課時間，不看星期幾）。表單沒有班級時區，結束時刻
 * 以瀏覽器當地時間解讀，後端仍以班級時區為準，只差在時區偏移內的邊界。
 */
function scheduleAlreadyEnded(form, now) {
  if (!(now instanceof Date) || Number.isNaN(now.getTime())) return false;
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(form.endDate ?? ""));
  if (!match) return false;
  const latestEnd = form.slots
    .map((slot) => String(slot.endTime ?? ""))
    .filter(Boolean)
    .sort()
    .at(-1);
  if (!latestEnd) return false;
  const [hour, minute] = latestEnd.split(":").map(Number);
  if (Number.isNaN(hour) || Number.isNaN(minute)) return false;
  const endsAt = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]), hour, minute);
  return now >= endsAt;
}

/**
 * 這份課表為什麼還不能存；可以存回 null。規則與後端相同
 * （class_schedule.slot_problem、validate_schedule_span、ensure_schedule_not_ended
 * 加上「期間內至少要有一次上課」），先擋下來老師不必等伺服器回錯。
 * now 只是給測試用的，畫面不傳就用實際時間。
 */
export function scheduleProblem(form, now = new Date()) {
  const first = dayStamp(form.startDate);
  const last = dayStamp(form.endDate);
  if (Number.isNaN(first) || Number.isNaN(last)) return "dates_missing";
  if (last < first) return "date_order";
  if (!form.slots.length) return "no_slots";
  if (form.slots.length > MAX_SLOTS) return "too_many_slots";
  if (form.slots.some((slot) => !slot.startTime || !slot.endTime)) return "time_missing";
  // "HH:MM" 字串可以直接比大小
  if (form.slots.some((slot) => slot.endTime <= slot.startTime)) return "end_not_after_start";
  const overlaps = form.slots.some((slot, index) =>
    form.slots.some(
      (other, otherIndex) =>
        otherIndex > index &&
        Number(other.weekday) === Number(slot.weekday) &&
        slot.startTime < other.endTime &&
        other.startTime < slot.endTime,
    ),
  );
  if (overlaps) return "overlap";
  if (scheduleTooLong(first, last, form.slots)) return "too_long";
  if (countMeetings(form) === 0) return "no_sessions";
  if (scheduleAlreadyEnded(form, now)) return "already_ended";
  return null;
}

export function classSchedulePayload(form) {
  return {
    name: form.name.trim(),
    term: form.term.trim() || i18n.t("classScheduleForm.unspecifiedTerm", { ns: "teaching" }),
    location: form.location.trim() || null,
    start_date: form.startDate,
    end_date: form.endDate,
    // 既有的時段帶 id：它各週的主題、教材、AI 導師檢查都留著，只是日期跟著搬；新增的不帶
    slots: form.slots.map((slot) => ({
      ...(slot.id ? { id: slot.id } : {}),
      weekday: Number(slot.weekday),
      start_time: slot.startTime,
      end_time: slot.endTime,
    })),
    boot_lead_minutes: Number(form.bootLeadMinutes),
    shutdown_grace_minutes: Number(form.shutdownGraceMinutes),
  };
}

export const BOOT_LEAD_OPTIONS = [0, 5, 10, 15, 30];
export const SHUTDOWN_GRACE_OPTIONS = [0, 10, 30, 60];
