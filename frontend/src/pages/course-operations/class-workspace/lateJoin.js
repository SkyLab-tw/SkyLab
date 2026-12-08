/**
 * lateJoin.js
 * 「補加」是班級已經開始上課（active）後，老師把晚到的學生加進名單，
 * 系統立刻替他照班級的每個機器節點各建一台機器。這裡的三個純函式回答名單頁要問的事：
 * - lateJoinRowState：這位補加的學生，機器還在建、建失敗、建好但網路還沒套完或設定失敗，還是都好了？
 * - hasLateJoinInFlight：這個班級還有補加的學生機器在建、或網路還沒套完嗎？（有的話名單頁要繼續輪詢）
 * - lateJoinAllowance：現在能不能再補加、還剩幾個名額？（管理員不受名額限制）
 * - provisionPolling：班級頁要不要輪詢建機進度、可不可以請後端 reconcile？
 *
 * 輸入是 ClassWorkspacePage.jsx 的 normalizeClass 產生的班級物件。
 */

/** 這兩種機器狀態都代表這台機器沒建成，不會再自己變好 */
const FAILED_MACHINE_STATUSES = ["failed", "reclaimed"];

/** 這兩種狀態代表後端還在處理，名單頁要繼續輪詢 */
const IN_FLIGHT_STATES = ["building", "networkPending"];

/**
 * 補加學生的機器建置進度。機器失敗優先於還在建與網路設定；網路設定要等每台機器都建好才算數。
 * 機器都建好之後，後端還要替他套網路設定（防火牆等拓樸），套完才把補加工作標成結束：
 * 還沒結束時 late_join_pending 為 true，這時不能當成就緒（之後可能失敗），上一次留下的失敗也先不算。
 *
 * @param {{ late_joined?: boolean, late_join_failed?: boolean, late_join_pending?: boolean, machines: { status: string }[] }} student
 * @param {number} nodeCount 班級的機器節點數（每位學生每個節點一台機器）
 * @returns {null | "building" | "machineFailed" | "networkPending" | "networkFailed" | "ready"} 不是補加的學生回 null
 */
export function lateJoinRowState(student, nodeCount) {
  if (!student.late_joined) return null;
  const { machines } = student;
  if (machines.some((machine) => FAILED_MACHINE_STATUSES.includes(machine.status))) return "machineFailed";
  if (machines.length < nodeCount || machines.some((machine) => machine.status !== "completed")) return "building";
  if (student.late_join_pending) return "networkPending";
  if (student.late_join_failed) return "networkFailed";
  return "ready";
}

/**
 * 班級上課中，且有補加的學生機器還在建、或建好了但網路還沒套完。
 *
 * @param {{ status: string, nodes: object[], students: object[] }} item
 * @returns {boolean}
 */
export function hasLateJoinInFlight(item) {
  if (item.status !== "active") return false;
  return item.students.some((student) => IN_FLIGHT_STATES.includes(lateJoinRowState(student, item.nodes.length)));
}

/**
 * 能不能再補加學生。只有上課中的班級能補加；管理員不受名額限制（remaining 為 null）。
 *
 * @param {{ status: string, lateJoin: { limit: number, used: number } }} item
 * @param {boolean} isAdmin
 * @returns {{ canAdd: boolean, remaining: number | null }}
 */
export function lateJoinAllowance(item, isAdmin) {
  if (item.status !== "active") return { canAdd: false, remaining: null };
  if (isAdmin) return { canAdd: true, remaining: null };
  const remaining = Math.max(item.lateJoin.limit - item.lateJoin.used, 0);
  return { canAdd: remaining > 0, remaining };
}

/**
 * 建機進度要不要輪詢。整班在審核／建機中（building）時輪詢並定期請後端 reconcile；
 * 只有補加的學生機器在建（或網路還沒套完）時也要輪詢，但絕不 reconcile：reconcile 會重算班級狀態，
 * 補加不能讓可以上課的班級變成別的狀態。
 *
 * @param {{ status: string, nodes: object[], students: object[] }} item
 * @param {boolean} building 整班在審核或建機中
 * @returns {{ poll: boolean, reconcile: boolean }}
 */
export function provisionPolling(item, building) {
  return { poll: building || hasLateJoinInFlight(item), reconcile: building };
}
