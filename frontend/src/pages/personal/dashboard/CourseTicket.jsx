import { Fragment } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../../components/MIcon";
import { taipeiClock, taipeiDateKey } from "./taipeiDate";
import { ticketBarcode } from "./ticketBarcode";
import styles from "./CourseTicket.module.scss";

/* unscheduled：課程頁上沒有排課的課程（首頁的資料全來自課表，不會出現） */
const STATES = new Set(["now", "later", "available", "ended", "finished", "unscheduled"]);
const DAY = 86_400_000;

/* 票根右半的條碼固定畫這麼多條：它只是票券的花紋，條寬與間距由課程 id 決定，每門課不一樣 */
const BARS = 24;

/* 課表的 session_date 是班級時區（預設台北）的日曆日，今天也用同一個時區取 */
function taipeiToday(now, timeZone = "Asia/Taipei") {
  const [year, month, day] = taipeiDateKey(now, timeZone).split("-").map(Number);
  return Date.UTC(year, month - 1, day);
}

/* 時間也用班級時區取，與日期格的 session_date 同一個日曆日，不依瀏覽器時區 */
function taipeiTime(value, timeZone = "Asia/Taipei") {
  const date = new Date(value);
  return value && !Number.isNaN(date.getTime()) ? taipeiClock(date, timeZone) : "";
}

/* 今天／明天／後天交給 Intl（不必另開翻譯字串），更遠的寫月日與星期 */
export function sessionDayLabel(sessionDate, now, lang, timeZone = "Asia/Taipei") {
  const [year, month, day] = String(sessionDate ?? "").split("-").map(Number);
  if (!year || !month || !day) return "";
  const target = Date.UTC(year, month - 1, day);
  const days = Math.round((target - taipeiToday(now, timeZone)) / DAY);
  if (days >= 0 && days <= 2) {
    const text = new Intl.RelativeTimeFormat(lang, { numeric: "auto" }).format(days, "day");
    return text.charAt(0).toLocaleUpperCase(lang) + text.slice(1);
  }
  return new Intl.DateTimeFormat(lang, {
    month: "numeric", day: "numeric", weekday: "short", timeZone: "UTC",
  }).format(target);
}

/**
 * 課程票券（首頁「目前加入的課堂」與「我的課程」頁共用）：整張卡是一張票。兩側缺口與撕線把票面（何時、何地、誰教）和票根分開，
 * 票根左邊是「進入課程 →」（整張票都能按，票根把入口寫明白），右半一排條碼當花紋（不代表進度）。
 * 課程就是學生所在的班級：id 是班級 id、title 是班級名稱。
 * 時間地點欄位來自 /courses/schedule；沒有的資料（例如未設定教室）就不畫那一格。
 *
 * @param {boolean} [demo]      導覽專用的模擬課程：虛線外框＋「安全模擬」標籤（導覽文案有提到這兩個）
 * @param {string}  [guide]     整張票的 data-guide
 * @param {string}  [openGuide] 票根的 data-guide（導覽的「點進課程」步驟點這裡）
 */
export default function CourseTicket({ course, onOpen, now = Date.now(), demo = false, guide, openGuide }) {
  const { t, i18n } = useTranslation("personal");
  const state = STATES.has(course.state) ? course.state : null;
  const statusText = demo ? t("StudentCoursesPage.guideDemoBadge")
    : state ? t(`CourseTicket.status.${state}`) : null;
  const timeZone = course.timezone || "Asia/Taipei";
  const day = sessionDayLabel(course.session_date, now, i18n.language, timeZone);
  const start = taipeiTime(course.start_at, timeZone);
  const end = taipeiTime(course.end_at, timeZone);
  /* 老師沒有填姓名時後端回 email，這時不加稱謂 */
  const teacher = !course.teacher ? ""
    : course.teacher.includes("@") ? course.teacher
      : t("CourseTicket.teacher", { name: course.teacher });
  const fields = [
    day && { key: "date", label: t("CourseTicket.date"), value: day },
    start && end && { key: "time", label: t("CourseTicket.time"), value: `${start}–${end}` },
    course.location && { key: "room", label: t("CourseTicket.room"), value: course.location },
  ].filter(Boolean);
  const bars = ticketBarcode(course.id, BARS, 0);

  return (
    <button type="button" className={styles.ticket} data-state={state ?? undefined} onClick={onOpen}
      data-demo={demo || undefined} data-guide={guide} data-guide-demo={demo ? "true" : undefined}>
      <span className={styles.paper}>
        <span className={styles.main}>
          {statusText && <span className={styles.status}>{statusText}</span>}
          <strong className={styles.title}>{course.title}</strong>
          {teacher && <span className={styles.teacher}>{teacher}</span>}
          {fields.length > 0 && (
            <span className={styles.fields}>
              {fields.map((field) => (
                <span key={field.key} className={styles.field}>
                  <span className={styles.fieldLabel}>{field.label}</span>
                  <span className={styles.fieldValue}>{field.value}</span>
                </span>
              ))}
            </span>
          )}
        </span>

        <span className={styles.stub} data-guide={openGuide}>
          <span className={styles.open}>
            {t("CourseTicket.open")}
            <MIcon name="arrow_forward" size={16} />
          </span>
          <span className={styles.barcode} aria-hidden="true">
            {bars.map((bar, index) => (
              <Fragment key={index}>
                <span className={styles.bar} style={{ flexGrow: bar.width }} />
                {bar.gap > 0 && <span style={{ flexGrow: bar.gap }} />}
              </Fragment>
            ))}
          </span>
        </span>
      </span>
    </button>
  );
}
