import { joinList } from "../../utils/joinList";
import { parseStudentEmails } from "./classWeeks";

/* 名單上「還沒有帳號的信箱」：學生還沒註冊、老師卻要先把機器建好時，可以先加入名單。
   加入學生的回應把找不到帳號的信箱放在 not_found，平台有開放註冊時 invite_available 是 true。
   建立班級第二步與班級工作頁的加入學生視窗共用這幾支。 */

/** 這次回應裡可以「先加入名單」的信箱；平台沒開放註冊時一個都沒有。 */
export function invitableEmails(result) {
  return result?.invite_available ? result.not_found ?? [] : [];
}

/** 輸入框裡還留著的那幾個：老師改掉的（修正打錯的字、刪掉）就不再算，免得加進去的不是畫面上看到的。 */
export function pendingInviteEmails(text, unregistered) {
  if (!unregistered.length) return unregistered;
  const typed = new Set(parseStudentEmails(text));
  return unregistered.filter((email) => typed.has(email));
}

/** 先加入名單之後輸入框該留下什麼：沒加進去的（不是有效的 Email、不能加入的帳號）留著讓老師修。 */
export function emailsAfterInvite(text, sent, result) {
  const rejected = new Set(rejectedRosterEmails(result));
  const done = new Set(sent.filter((email) => !rejected.has(email)));
  return parseStudentEmails(text).filter((email) => !done.has(email));
}

/** 這次沒加進名單、要留在輸入框讓老師修正或刪除的：找不到、角色不符、不是有效的 Email、有帳號但現在不能加入。 */
export function rejectedRosterEmails(result) {
  return [
    ...(result?.not_found ?? []),
    ...(result?.invalid_role ?? []),
    ...(result?.invalid_email ?? []),
    ...(result?.unavailable ?? []).map((row) => row.email),
  ];
}

/* 有帳號但現在不能加入名單的原因（後端 class_roster_service 回應的 unavailable.reason）；
   較新的後端多了原因時先用通用的說法，不把原始代碼顯示給老師 */
const REFUSAL_KEYS = {
  inactive: "RosterRefusal.inactive",
  deleted: "RosterRefusal.deleted",
  pending_review: "RosterRefusal.pending_review",
  rejected: "RosterRefusal.rejected",
  duplicate: "RosterRefusal.duplicate",
};

/** 回應裡讀不出 Email 的值、有帳號但現在不能加入的帳號，各寫成一句（每個原因一句）；t 是 teaching 命名空間的。
    找不到與角色不符各頁原本就有自己的說法，不在這裡。 */
export function rosterProblemNotices(result, t) {
  const notices = [];
  const invalid = result?.invalid_email ?? [];
  if (invalid.length) notices.push(t("RosterRefusal.invalidEmail", { list: joinList(invalid) }));
  const byKey = new Map();
  for (const { email, reason } of result?.unavailable ?? []) {
    const key = Object.hasOwn(REFUSAL_KEYS, reason) ? REFUSAL_KEYS[reason] : "RosterRefusal.other";
    byKey.set(key, [...(byKey.get(key) ?? []), email]);
  }
  for (const [key, emails] of byKey) notices.push(t(key, { list: joinList(emails) }));
  return notices;
}
