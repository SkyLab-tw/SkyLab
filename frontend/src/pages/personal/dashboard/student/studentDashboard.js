import i18n from "../../../../i18n";
import { formatMonthDay, formatTime } from "../../../../utils/formatDate";
import { taipeiDateKey } from "../taipeiDate";

/* 學生課程頁與首頁共用的純邏輯；不含任何畫面，方便單獨測試。開機並等開完的流程在 services/machineLaunch。 */

const defaultT = (key) => i18n.t(key, { ns: "personal" });

/** 把任意進度值收斂成 0–100 的整數。 */
export function toPercent(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 0;
  return Math.max(0, Math.min(100, Math.round(number)));
}

/**
 * 從課程或章節清單挑出「現在該做的那一個」。
 * 優先順序：進行中（0 < 進度 < 100）→ 尚未完成 → 第一筆。
 */
export function pickInProgress(items) {
  const list = items ?? [];
  return (
    list.find((item) => toPercent(item.progress_percent) > 0 && toPercent(item.progress_percent) < 100)
    ?? list.find((item) => toPercent(item.progress_percent) < 100)
    ?? list[0]
    ?? null
  );
}

/** 本週：上課日期在今天（含，台北日曆日）以前的最後一週；學期還沒開始時取第一週。 */
export function pickCurrentWeek(weeks, now = new Date()) {
  const sorted = [...(weeks ?? [])].sort((left, right) => (
    String(left.session_date ?? "").localeCompare(String(right.session_date ?? ""))
    || (left.week_number ?? 0) - (right.week_number ?? 0)
  ));
  const todayKey = taipeiDateKey(now);
  return [...sorted].reverse().find((week) => String(week.session_date ?? "") <= todayKey)
    ?? sorted[0]
    ?? null;
}

/** 保留已發布到今天（含，台北日曆日）的任務，排除未來任務，並依發布日期由舊到新排列。 */
export function assignmentsUntilToday(assignments, now = new Date()) {
  const todayKey = taipeiDateKey(now);
  return [...(assignments ?? [])]
    .filter((assignment) => {
      if (!assignment?.approved_at) return true;
      const approvedAt = new Date(assignment.approved_at);
      return !Number.isNaN(approvedAt.getTime()) && taipeiDateKey(approvedAt) <= todayKey;
    })
    .sort((left, right) => {
      const leftTime = left.approved_at ? new Date(left.approved_at).getTime() : 0;
      const rightTime = right.approved_at ? new Date(right.approved_at).getTime() : 0;
      return leftTime - rightTime;
    });
}

/** 任務列上的發布日期；沒有日期或格式錯誤時退回「已發布」。 */
export function formatAssignmentDate(value, t = defaultT) {
  return formatMonthDay(value, t("studentDashboard.published"));
}

/** 把課表 API 的扁平欄位收進 schedule 物件；時間為 HH:MM（24 小時制），無法解析時留空。 */
export function normalizeSchedule(row) {
  return {
    ...row,
    schedule: {
      state: row.state,
      label: row.label,
      time: `${formatTime(row.start_at, "")}–${formatTime(row.end_at, "")}`,
      teacher: row.teacher,
      place: row.location,
    },
  };
}

/**
 * 合併「課程定義的機器」與「我的資源即時狀態」。
 */
export function buildPracticeMachines(classMachines, resources) {
  const machines = (classMachines ?? []).map((machine) => {
    const resource = (resources ?? []).find(
      (item) => machine.vmid != null && Number(item.vmid) === Number(machine.vmid),
    );
    return {
      ...machine,
      ...resource,
      classMachineName: machine.name,
      classMachineRole: machine.role,
      type: resource?.type ?? machine.resource_type,
      name: resource?.name ?? machine.name,
    };
  });

  return machines;
}

/** 課堂機器按鈕的文字；學生只看到狀態，不提供手動開關機。 */
export function practiceMachineActionLabel(machine, openingMachineId = null, t = defaultT) {
  if (machine?.vmid == null) return t("studentDashboard.actionConfiguring");
  if (openingMachineId === machine.vmid || machine.status === "starting") return t("studentDashboard.actionStarting");
  if (machine.status === "running") return t("studentDashboard.actionEnter");
  return t("studentDashboard.actionStartAndEnter");
}
