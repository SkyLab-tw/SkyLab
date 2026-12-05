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

/** 先加入名單之後輸入框該留下什麼：沒加進去的（不是有效的 Email、不是學生帳號）留著讓老師修。 */
export function emailsAfterInvite(text, sent, result) {
  const rejected = new Set([
    ...(result.not_found ?? []),
    ...(result.invalid_email ?? []),
    ...(result.invalid_role ?? []),
  ]);
  const done = new Set(sent.filter((email) => !rejected.has(email)));
  return parseStudentEmails(text).filter((email) => !done.has(email));
}
