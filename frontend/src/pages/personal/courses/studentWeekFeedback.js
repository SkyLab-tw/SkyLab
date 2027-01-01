/* 學生週次頁：把一個檢查點的最新檢查結果換成畫面上的狀態 */

const SCRIPT_CHECK_STATUS = {
  pass: "passed",
  fail: "failed",
  warning: "partial",
  unknown: "needs_review",
  skipped: "needs_review",
  /* 已取證但等老師核查，與老師端的待核查狀態一致 */
  collected: "needs_review",
};

/* 這個檢查點沒有逐項判定時的狀態：只反映「檢查有沒有跑完」，
   不能把整次執行的「完成」當成這一項通過 */
function statusWithoutVerdict(check) {
  if (check.status === "running" || check.status === "pending") return check.status;
  if (check.error || check.status === "failed" || check.status === "cancelled") return "env_error";
  return "pending";
}

export function feedbackFor(checkpoint) {
  const check = checkpoint.latest_check;
  if (!check) return { score: null, maxScore: null, text: "", status: "none" };
  const item = (check.items ?? []).find((entry) => entry.item_id === checkpoint.id);
  const itemStatus = SCRIPT_CHECK_STATUS[item?.status]
    ?? (["passed", "failed", "partial", "needs_review"].includes(item?.status)
      ? item.status
      : null);
  /* 執行失敗時這一項會是 unknown：那不是等老師核查，而是執行異常，
     不能因為有逐項紀錄就蓋掉錯誤。執行成功時後端也會把腳本的 errors
     放進 check.error（例如單一步驟找不到檔案），那不代表這次執行失敗，
     是否執行失敗一律以後端明確標示的 execution_failed 為準 */
  const status = item?.status === "unknown" && check.execution_failed
    ? "env_error"
    : itemStatus || statusWithoutVerdict(check);
  return {
    score: item?.score ?? check.score,
    maxScore: item?.max_score ?? check.max_score,
    text: item?.comment || check.summary || check.error || "",
    status,
  };
}
