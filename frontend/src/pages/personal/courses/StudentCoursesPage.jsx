import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import EmptyState from "../../../components/EmptyState/EmptyState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import MIcon from "../../../components/MIcon";
import PageHeader from "../../../components/PageHeader/PageHeader";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { useCourseClassesQuery, useCourseScheduleQuery } from "../../../queries/courses";
import CourseTicket from "../dashboard/CourseTicket";
import styles from "./StudentCoursesPage.module.scss";

/* 票券要的時間地點欄位只在課表裡；我的班級清單只有 id 與名稱 */
const SCHEDULE_FIELDS = ["state", "session_date", "start_at", "end_at", "location", "teacher", "timezone"];

const EMPTY = [];

/** 我的班級併上課表的時間地點；沒排課的課程標成 unscheduled（兩邊的 id 都是班級 id）。
 *  課表還沒載到（失敗或載入中）時 schedules 不是陣列：不猜課表狀態，票券不畫狀態，
 *  免得把讀取失敗或正在上課的課程誤標成「可以開始」；班級清單自己帶的 ended
 *  是後端依狀態與結束日算好的，課表載不到時照樣標成 finished（課程已結束）。
 *  課表載到了但找不到這門課時，只有 ended 的課程標成 finished，
 *  其餘才標成 unscheduled（真的沒排課），不把已結束的班級說成可以開始。
 *  finished 與課表 API 的 ended（今天這堂課已經上完）是不同的狀態，不可混用 */
function mergeSchedule(courses, schedules) {
  if (!Array.isArray(schedules)) {
    return courses.map((course) => (course.ended ? { ...course, state: "finished" } : course));
  }
  const scheduleByClassId = new Map(schedules.map((row) => [String(row.id), row]));
  return courses.map((course) => {
    const row = scheduleByClassId.get(String(course.id));
    const scheduleFields = row
      ? Object.fromEntries(SCHEDULE_FIELDS.map((key) => [key, row[key]]))
      : course.ended
        ? { state: "finished" }
        : { state: "unscheduled" };
    return { ...course, ...scheduleFields };
  });
}

export default function StudentCoursesPage() {
  const { t } = useTranslation("personal");
  const navigate = useNavigate();
  const [guideDemo, setGuideDemo] = useState(false);

  /* 課程清單與課表跟首頁、課程頁共用快取；課表載不到時課程照樣列出（沒有時間地點，也不猜狀態） */
  const classesQuery = useCourseClassesQuery();
  const scheduleQuery = useCourseScheduleQuery();
  /* 首次載入還沒有資料才算載入中／載入失敗；背景刷新失敗沿用上一份。
     首載失敗後背景重試期間維持失敗畫面，不閃回載入中（見 useQueryView） */
  const classesView = useQueryView(classesQuery);
  const scheduleView = useQueryView(scheduleQuery);
  const view = {
    loading: classesView.loading || scheduleView.loading,
    hasError: Boolean(classesView.error || scheduleView.error),
    courses: mergeSchedule(
      Array.isArray(classesQuery.data) ? classesQuery.data : EMPTY,
      Array.isArray(scheduleQuery.data) ? scheduleQuery.data : null,
    ),
  };

  useEffect(() => {
    const handleGuideState = (event) => {
      setGuideDemo(Boolean(event.detail?.open && event.detail?.id === "courses"));
    };
    window.addEventListener("skylab:user-guide-state", handleGuideState);
    return () => window.removeEventListener("skylab:user-guide-state", handleGuideState);
  }, []);
  if (view.loading) {
    return (
      <div className={styles.page}>
        <LoadingState fullPage text={t("StudentCoursesPage.loading")} />
      </div>
    );
  }

  return (
    <div className={styles.page}>
      <PageHeader title={t("StudentCoursesPage.title")} />

      {view.hasError && (
        <div className={styles.notice} role="alert">
          <MIcon name="cloud_off" size={20} />
          <span>{t("Error.generic", { ns: "common" })}</span>
        </div>
      )}

      {view.courses.length > 0 || guideDemo ? (
        <section className={styles.courseGrid} aria-label={t("StudentCoursesPage.listAria")}>
          {guideDemo && (
            <CourseTicket demo guide="course-demo-card" openGuide="course-demo-open" course={{
              id: "demo",
              title: t("StudentCoursesPage.guideDemoTitle"),
            }} onOpen={() => navigate("/courses/demo", { state: { from: "/courses" } })} />
          )}
          {view.courses.map((course) => (
            <CourseTicket key={course.id} course={course} guide="course-card"
              onOpen={() => navigate(`/courses/${course.id}`, { state: { from: "/courses" } })} />
          ))}
        </section>
      ) : (
        <EmptyState
          icon="school"
          title={t("StudentCoursesPage.emptyTitle")}
          description={t("StudentCoursesPage.emptyDescription")}
        />
      )}
    </div>
  );
}
