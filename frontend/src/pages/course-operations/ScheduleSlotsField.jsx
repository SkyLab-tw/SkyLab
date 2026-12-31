import { useId } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import {
  MAX_SLOTS,
  addSlot,
  countMeetings,
  removeSlot,
  scheduleProblem,
  updateSlot,
} from "./classScheduleForm";
import styles from "./ScheduleSlotsField.module.scss";

const WEEKDAYS = [0, 1, 2, 3, 4, 5, 6];

const PROBLEM_KEYS = {
  dates_missing: "ScheduleSlotsField.problemDatesMissing",
  date_order: "ScheduleSlotsField.problemDateOrder",
  no_slots: "ScheduleSlotsField.problemSlotCount",
  too_many_slots: "ScheduleSlotsField.problemSlotCount",
  time_missing: "ScheduleSlotsField.problemTimeMissing",
  end_not_after_start: "ScheduleSlotsField.problemEndNotAfterStart",
  overlap: "ScheduleSlotsField.problemOverlap",
  too_long: "ScheduleSlotsField.problemTooLong",
  no_sessions: "ScheduleSlotsField.problemNoSessions",
  already_ended: "ScheduleSlotsField.problemAlreadyEnded",
};

/* 每週上課時段：一週上幾次就幾列，各列自己的星期與時間（至少一列、最多 MAX_SLOTS 列）。
   建立班級第一步與班級工作頁的「編輯課表」共用；表單的值與規則都在 classScheduleForm，
   這裡只畫欄位，並在下方即時告訴老師這份課表期間內共幾次上課，或為什麼還不能存
   （能不能送出由頁面用同一支 scheduleProblem 判斷；ref 給頁面在擋下送出時把游標帶過來）。 */
export default function ScheduleSlotsField({ form, onChange, disabled = false, className = "", ref }) {
  const { t } = useTranslation("teaching");
  const labelId = useId();
  const problem = scheduleProblem(form);
  const removable = form.slots.length > 1;

  return (
    <div ref={ref} className={`${styles.field} ${className}`} role="group" aria-labelledby={labelId} data-guide="class-schedule-slots">
      <span id={labelId} className={styles.label}>{t("ScheduleSlotsField.label")}</span>
      <ul className={styles.rows}>
        {form.slots.map((slot) => (
          <li key={slot.key} className={styles.row} data-slot-row>
            <select
              aria-label={t("ScheduleSlotsField.weekdayAria")}
              value={slot.weekday}
              disabled={disabled}
              onChange={(event) => onChange(updateSlot(form, slot.key, { weekday: Number(event.target.value) }))}
            >
              {WEEKDAYS.map((weekday) => (
                <option key={weekday} value={weekday}>{t(`ClassSchedule.weekdayLong${weekday}`, { ns: "common" })}</option>
              ))}
            </select>
            <div className={styles.timePair}>
              <input
                type="time"
                aria-label={t("ScheduleSlotsField.startAria")}
                value={slot.startTime}
                disabled={disabled}
                onChange={(event) => onChange(updateSlot(form, slot.key, { startTime: event.target.value }))}
              />
              <i>{t("ScheduleSlotsField.timeRangeSeparator")}</i>
              <input
                type="time"
                aria-label={t("ScheduleSlotsField.endAria")}
                value={slot.endTime}
                disabled={disabled}
                onChange={(event) => onChange(updateSlot(form, slot.key, { endTime: event.target.value }))}
              />
            </div>
            {/* 至少要留一個時段：只剩一列時不放移除鈕（欄寬照留，列不會跳） */}
            {removable && (
              <button
                type="button"
                className={styles.remove}
                aria-label={t("ScheduleSlotsField.removeSlot")}
                title={t("ScheduleSlotsField.removeSlot")}
                disabled={disabled}
                onClick={() => onChange(removeSlot(form, slot.key))}
              >
                <MIcon name="close" size={17} />
              </button>
            )}
          </li>
        ))}
      </ul>
      <div className={styles.footer}>
        <button
          type="button"
          className={styles.add}
          disabled={disabled || form.slots.length >= MAX_SLOTS}
          onClick={() => onChange(addSlot(form))}
        >
          <MIcon name="add" size={16} />
          {t("ScheduleSlotsField.addSlot")}
        </button>
        {problem
          ? <p role="alert" className={styles.problem}>{t(PROBLEM_KEYS[problem], { max: MAX_SLOTS })}</p>
          : <p className={styles.count}>{t("ScheduleSlotsField.meetingCount", { count: countMeetings(form) })}</p>}
      </div>
    </div>
  );
}
