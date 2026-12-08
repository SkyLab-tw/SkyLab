/* 班級建立精靈（ClassSetupPage）與班級工作頁（ClassWorkspacePage）共用的學生名單與週次規則，
   兩頁說法要一致，改規則只改這裡 */

import { describeSchedule } from "../../utils/classSchedule";

/**
 * 班級頁首的副標：幾位學生、幾個課次、每週什麼時候上課（一週好幾次就每個時段都寫）。
 * 班級工作頁與 AI 導師檢查頁是同一個班級的兩頁，共用這一句；t 是 teaching 命名空間的。
 */
export function classSubtitle(item, t) {
  return t("ClassWorkspacePage.subtitleTemplate", {
    students: item.students.length,
    weeks: item.weeks.length,
    schedule: describeSchedule(item.schedule_slots),
  });
}

/* 通訊錄複製出來的「王小明 <s1@school.edu>」「<s1@school.edu>」：只取角括號裡的位址。
   後端 roster_csv.normalize_email 讀每一格用同一條規則，兩邊讀出來的位址才會一樣
   （不一樣時，查帳號查不到，先加入名單時卻替同一個信箱又留一個帳號） */
const NAMED_ADDRESS = /^[^<>]*<([^<>]*)>$/;

function rosterAddress(item) {
  const value = item.trim();
  const named = value.match(NAMED_ADDRESS);
  return (named ? named[1].trim() : value).toLowerCase();
}

/** 把老師貼上的名單拆成 email：逗號、分號與換行分開每一筆，一筆不是「名字 <信箱>」時空白也算分隔；轉小寫並去重 */
export function parseStudentEmails(value) {
  const items = String(value)
    .split(/[,;\r\n]+/)
    .flatMap((entry) => (NAMED_ADDRESS.test(entry.trim()) ? [entry] : entry.split(/\s+/)))
    .map(rosterAddress)
    .filter(Boolean);
  return [...new Set(items)];
}

// 後端只把這兩種狀態的週次送到學生端（weekly_task_service.VISIBLE_WEEK_STATUSES）。
export const VISIBLE_WEEK_STATUSES = ["published", "completed"];

export function isWeekVisible(week) {
  return VISIBLE_WEEK_STATUSES.includes(week?.status);
}

export function visibleWeekCount(weeks) {
  return weeks.filter(isWeekVisible).length;
}

/** 週次教材的送出格式：只送已上傳檔案的 id，storage_key 由後端依 id 查回（不接受前端指定） */
export function weekFilesPayload(files) {
  return (files ?? [])
    .filter((file) => file.id)
    .map((file) => ({
      id: String(file.id),
      target_path: file.target_path ?? null,
    }));
}
