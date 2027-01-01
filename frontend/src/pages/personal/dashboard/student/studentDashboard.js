import i18n from "../../../../i18n";
import { formatMonthDay } from "../../../../utils/formatDate";
import { compareMeetings, currentMeeting } from "../../../../utils/classSchedule";
import { taipeiClock, taipeiDateKey } from "../taipeiDate";

/* 學生課程頁與首頁共用的純邏輯；不含任何畫面，方便單獨測試。開機並等開完的流程在 services/machineLaunch。 */

const defaultT = (key) => i18n.t(key, { ns: "personal" });

/**
 * 本週：上課日期在今天（含，班級時區日曆日）以前的最後一次上課；學期還沒開始時取第一次。
 * 一週上好幾次的課每次上課各是一筆；同一天有兩段時，下一段開始了才換過去（規則在 currentMeeting）。
 */
export function pickCurrentWeek(weeks, now = new Date(), timeZone = "Asia/Taipei") {
  const sorted = [...(weeks ?? [])].sort(compareMeetings);
  return currentMeeting(sorted, taipeiDateKey(now, timeZone), taipeiClock(now, timeZone));
}

/** 保留已發布到今天（含，班級時區日曆日）的任務，排除未來任務，並依發布日期由舊到新排列。 */
export function assignmentsUntilToday(assignments, now = new Date(), timeZone = "Asia/Taipei") {
  const todayKey = taipeiDateKey(now, timeZone);
  return [...(assignments ?? [])]
    .filter((assignment) => {
      if (!assignment?.approved_at) return true;
      const approvedAt = new Date(assignment.approved_at);
      return !Number.isNaN(approvedAt.getTime()) && taipeiDateKey(approvedAt, timeZone) <= todayKey;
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

/* 時間用班級時區取，與課程日曆日（session_date）同一個日曆日，不依瀏覽器時區 */
function taipeiTime(value, timeZone = "Asia/Taipei") {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime()) ? taipeiClock(date, timeZone) : "";
}

/** 把課表 API 的扁平欄位收進 schedule 物件；時間為 HH:MM（24 小時制），起訖任一無法解析時留空。 */
export function normalizeSchedule(row) {
  const timeZone = row?.timezone || "Asia/Taipei";
  const start = taipeiTime(row.start_at, timeZone);
  const end = taipeiTime(row.end_at, timeZone);
  return {
    ...row,
    schedule: {
      state: row.state,
      label: row.label,
      time: start && end ? `${start}–${end}` : "",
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
