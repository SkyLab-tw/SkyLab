import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import MIcon from "../../../components/MIcon";
import Disclosure from "../../../components/Disclosure/Disclosure";
import PageHeader from "../../../components/PageHeader/PageHeader";
import Stepper from "../../../components/Stepper/Stepper";
import EmptyState from "../../../components/EmptyState/EmptyState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EnvironmentChoice from "../EnvironmentChoice";
import GroupImportDialog from "../GroupImportDialog";
import InstructorMachineToggle from "../InstructorMachineToggle";
import ScheduleSlotsField from "../ScheduleSlotsField";
import UnregisteredInvite from "../UnregisteredInvite";
import { emailsAfterInvite, invitableEmails, pendingInviteEmails, rejectedRosterEmails, rosterProblemNotices } from "../rosterInvite";
import useDialogPresence from "../../../hooks/useDialogPresence";
import shared from "../CourseOperations.module.scss";
import { TeachingClassesService } from "../../../services/teachingClasses";
import { usePublishedCourseEnvironmentsQuery } from "../../../queries/courseEnvironments";
import {
  useClassCapacityPreviewQuery,
  useTeachingClassCacheUpdater,
  useTeachingClassQuery,
} from "../../../queries/teachingClasses";
import { focusInvalidField } from "../../../utils/focusField";
import { formatDate } from "../../../utils/formatDate";
import { joinClauses, joinList } from "../../../utils/joinList";
import { countedInWeeks, describeSchedule, meetingLabel } from "../../../utils/classSchedule";
import {
  BOOT_LEAD_OPTIONS,
  classSchedulePayload,
  createClassScheduleForm,
  rocTermOf,
  scheduleProblem,
  SHUTDOWN_GRACE_OPTIONS,
} from "../classScheduleForm";
import { parseStudentEmails, VISIBLE_WEEK_STATUSES, visibleWeekCount, weekFilesPayload } from "../classWeeks";
import { capacityNodeRows, mbToGb } from "../capacityFormat";
import styles from "./ClassSetupPage.module.scss";
import useAiScreen from "../../../hooks/useAiScreen";
import { useToast } from "../../../hooks/useToast";
import { useLoadError } from "../../../hooks/useQueryLoadState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useUnsavedChanges, useUnsavedChangesGuard } from "../../../contexts/UnsavedChangesContext";

const STEPS = [
  ["basic", "ClassSetupPage.stepBasicLabel"],
  ["students", "ClassSetupPage.stepStudentsLabel"],
  ["environment", "ClassSetupPage.stepEnvironmentLabel"],
  ["tasks", "ClassSetupPage.stepTasksLabel"],
  ["review", "ClassSetupPage.stepReviewLabel"],
];

export function weekPayload(weeks, { publish = false } = {}) {
  return weeks.map((week) => {
    const title = String(week.title ?? "").trim();
    const status = week.status ?? "draft";
    return {
      // 第幾週、哪個時段、哪一天由課表決定，這裡改不了；只用課次的 id 指定是哪一列
      id: String(week.id),
      title,
      // 精靈沒有選目標機器的欄位：班級頁設過的照原樣送回，不因為在這裡存一次就被清掉
      target_node_key: week.target_node_key ?? null,
      // 精靈沒有班級頁那種逐週發布鈕；少了這個開關，老師填好的主題會全部停在
      // 草稿，班級建好、狀態變成可上課，學生端卻一週內容都看不到。
      // 取消勾選時已發布的週次要退回草稿，否則第一次存過後再取消，學生仍看得到；
      // 主題空白的已發布週次也要退回草稿，否則學生會看到沒有名稱的週次；
      // 已完成的週次不降級。
      status: status === "published" && (!publish || !title)
        ? "draft"
        : publish && title && !VISIBLE_WEEK_STATUSES.includes(status) ? "published" : status,
      files: weekFilesPayload(week.files),
    };
  });
}

export function templateBuilderPath(classId) {
  const returnTo = `/class-setup?classId=${encodeURIComponent(classId)}&step=3`;
  return `/course-template-management/new?returnTo=${encodeURIComponent(returnTo)}`;
}

function normalizeClass(item) {
  if (!item) return null;
  return {
    ...item,
    id: String(item.id),
    students: item.students ?? [],
    nodes: item.machine_nodes ?? [],
    weeks: item.weeks ?? [],
  };
}

/** 必要步驟（班級、學生、教學環境）存到後端後才能往後走；每週任務是選填，
 *  必要步驟都完成後第 4、5 步都能直接到。步驟列能點到哪、網址能停在哪都看這個。 */
export function furthestReachableStep({ saved, hasStudents, hasEnvironment }) {
  if (!saved) return 1;
  if (!hasStudents) return 2;
  if (!hasEnvironment) return 3;
  return 5;
}

const EMPTY = Object.freeze([]);

function titledWeekCount(weeks) {
  return (weeks ?? []).filter((week) => String(week.title ?? "").trim()).length;
}

/** 課表日期是 YYYY-MM-DD；補上當地午夜再格式化，時區在 UTC 以西時才不會差一天 */
function formatClassDay(value) {
  return value ? formatDate(`${value}T00:00:00`) : "—";
}

/** 「YYYY-MM-DD」轉成本地日期再推算學期；格式不符回 null */
function termForDateString(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value ?? ""));
  return match ? rocTermOf(new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))) : null;
}

/** 已存的學期是不是老師自己改過的：與由已存開始日期推算的學期不同就算自己改過；學期沒存時視為沒改過 */
function termWasEdited(savedTerm, savedStartDate) {
  const derived = termForDateString(savedStartDate);
  if (derived === null) return Boolean(savedTerm);
  return (savedTerm ?? derived) !== derived;
}

function SummaryLine({ done, optional = false, label, value, onOpen, disabled = false }) {
  const { t } = useTranslation("teaching");
  const status = done ? t("ClassSetupPage.summaryDone") : optional ? t("ClassSetupPage.summaryOptional") : t("ClassSetupPage.summaryPending");
  /* 完成的列左邊綠勾已經說了「完成」，右邊不再重複寫；「選填」「未完成」這類補充才寫出來。
     完成的狀態改由勾的 aria-label 唸給螢幕閱讀器 */
  return <button type="button" className={done ? styles.summaryDone : styles.summaryPending} disabled={disabled} onClick={onOpen}>
    <span role="img" aria-label={status}><MIcon name={done ? "check" : "radio_button_unchecked"} size={17} /></span>
    <div><strong>{label}</strong><small>{value}</small></div>
    {!done && <em>{status}</em>}
    <MIcon name="chevron_right" size={18} className={styles.summaryArrow} />
  </button>;
}

export default function ClassSetupPage() {
  const { t } = useTranslation("teaching");
  const navigate = useNavigate();
  const location = useLocation();
  const toast = useToast();
  const confirm = useConfirm();
  const { confirmLeave } = useUnsavedChanges();
  const [params, setParams] = useSearchParams();
  const classId = params.get("classId") ?? "";
  const requestedStep = Number(params.get("step") ?? 1);
  const wantedStep = Number.isFinite(requestedStep) ? Math.min(5, Math.max(1, Math.trunc(requestedStep))) : 1;
  const [initialForm] = useState(() => createClassScheduleForm());
  const [form, setForm] = useState(initialForm);
  const [item, setItem] = useState(null);
  const [templateId, setTemplateId] = useState("");
  const [emails, setEmails] = useState("");
  const [weeks, setWeeks] = useState([]);
  const [publishWeeks, setPublishWeeks] = useState(true);
  const [busy, setBusy] = useState(false);
  const [showGroupImport, setShowGroupImport] = useState(false);
  const groupImportDialog = useDialogPresence(showGroupImport);
  const [invalidField, setInvalidField] = useState("");
  /* 上次加入時找不到帳號、平台也允許「先加入名單」的信箱（學生還沒註冊）；實際要加入的只算輸入框裡還留著的 */
  const [unregistered, setUnregistered] = useState([]);
  const [draftOpen, setDraftOpen] = useState(false);
  const nameRef = useRef(null);
  const scheduleRef = useRef(null);
  const emailsRef = useRef(null);
  const fileRef = useRef(null);
  const classCache = useTeachingClassCacheUpdater();
  /* 儲存回應晚到時不能把已離開的頁面拉回來：卸載後只更新快取，不再導頁或改網址。
     termEditedRef 記住老師有沒有自己改過學期：沒改過時開始日期一變就依新日期重算學期 */
  const mountedRef = useRef(true);
  const termEditedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  /* 按鈕列貼在畫面底部、蓋著內容時才鋪玻璃底與分隔線；在卡片底部原位時透明，跟卡片融成一塊。
     卡片最底下放 1px 哨兵：看得到＝按鈕列在原位；看不到＝按鈕列正貼著畫面底部 */
  const [footerStuck, setFooterStuck] = useState(false);
  const footerObserverRef = useRef(null);
  const footerSentinelRef = useCallback((node) => {
    footerObserverRef.current?.disconnect();
    footerObserverRef.current = null;
    if (!node || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver(([entry]) => setFooterStuck(!entry.isIntersecting));
    observer.observe(node);
    footerObserverRef.current = observer;
  }, []);

  /* 班級草稿走 TanStack Query：進頁向伺服器拿最新的一份，回來後初始化表單一次；之後畫面上的班級只來自
     本頁寫入的回應，背景資料不會蓋掉打到一半的表單。第一步剛建好班級時網址才補上 classId，
     資料已經在手上（item 就是這個班級），不必再載 */
  const needsLoad = Boolean(classId) && item?.id !== classId;
  const classQuery = useTeachingClassQuery(classId || null, { enabled: needsLoad, forEditing: true });
  const classSettled = needsLoad && classQuery.isFetchedAfterMount && !classQuery.isFetching;
  const loadedClass = classSettled && classQuery.status === "success" ? classQuery.data : null;
  const loadFailure = classSettled && classQuery.status === "error" ? classQuery.error : null;
  const loadError = loadFailure ? loadFailure.message ?? t("ClassSetupPage.loadDraftFailed") : "";
  const loadRetryable = Boolean(loadFailure) && ![403, 404].includes(loadFailure.status);
  const loading = needsLoad && !loadFailure;

  /* 可選的教學環境（已發布）；環境編輯器發布後會把這份清單標成過期，回到第三步時就會重抓 */
  const publishedQuery = usePublishedCourseEnvironmentsQuery();
  const templates = publishedQuery.data ?? EMPTY;
  const templatesLoaded = publishedQuery.data !== undefined;
  /* 首載失敗看 useLoadError：沒資料時 v5 每次重抓（切回視窗）都清掉 error，訊息會先變 null 再回來，
     同一個錯誤每次切回視窗都再跳一次 */
  const { error: templatesLoadError, retry: retryTemplates } = useLoadError(publishedQuery);
  const templatesErrorMessage = templatesLoadError
    ? templatesLoadError?.message ?? t("ClassSetupPage.loadTemplatesFailed")
    : null;

  function markInvalid(key, ref) {
    setInvalidField(key);
    focusInvalidField(ref.current);
  }

  function clearInvalid(key) { setInvalidField((current) => (current === key ? "" : current)); }

  const selectedTemplate = templates.find((template) => String(template.versionId) === String(templateId));
  const studentsReady = Boolean(item?.students.length);
  const environmentReady = Boolean(item?.course_environment && item?.nodes.length);
  // 手改網址、舊書籤或上一頁回到還沒解鎖的步驟（沒建班就 ?step=2、沒選環境就 ?step=5）時一律拉回
  // 能到的最後一步；否則後面步驟會拿空 id 打 API 而 404，或在沒有環境時卡在容量預檢。
  const furthestStep = furthestReachableStep({ saved: Boolean(item), hasStudents: studentsReady, hasEnvironment: environmentReady });
  const step = Math.min(wantedStep, furthestStep);
  const savedTaskCount = titledWeekCount(item?.weeks);
  // 打勾只看已存到後端的實際進度，不因為「走過了」就打勾
  const doneSteps = [Boolean(item), studentsReady, environmentReady, savedTaskCount > 0, false];
  // 與班級頁的「建機準備 x/2」同一份定義，兩邊不會算出不同數字。
  const provisionReady = [studentsReady, environmentReady].filter(Boolean).length;
  const missingSteps = [!studentsReady && 2, !environmentReady && 3].filter(Boolean);

  // 各步驟要按「儲存並下一步」才會存；還沒存的修改在換步驟、離開頁面前先確認
  const savedForm = useMemo(() => (item ? createClassScheduleForm(item) : initialForm), [item, initialForm]);
  const savedTemplateId = item?.course_version_id ? String(item.course_version_id) : "";
  const stepDirty = [
    JSON.stringify(form) !== JSON.stringify(savedForm),
    emails.trim() !== "",
    templateId !== savedTemplateId,
    weeks.some((week, index) => String(week.title ?? "") !== String(item?.weeks[index]?.title ?? "")),
    false,
  ];
  useUnsavedChangesGuard(stepDirty.some(Boolean));

  /* 容量預檢只在第五步做。缺學生或缺環境根本不必問後端：直接說缺什麼，不要讓標題一直停在
     「正在執行容量預檢」。檢查中（含重新檢查）一律顯示檢查中，不拿上一次的結果當準 */
  const capacityWanted = step === 5 && Boolean(classId) && Boolean(item);
  const capacityMissing = [];
  if (!item?.students.length) capacityMissing.push(t("ClassSetupPage.needAtLeastOneStudent"));
  if (!item?.nodes.length) capacityMissing.push(t("ClassWorkspacePage.noEnvSelected"));
  const capacityQuery = useClassCapacityPreviewQuery(classId || null, { enabled: capacityWanted && capacityMissing.length === 0 });
  let capacity = null;
  if (capacityWanted && capacityMissing.length) capacity = { ready: false, issues: capacityMissing };
  else if (capacityWanted && !capacityQuery.isFetching) {
    capacity = capacityQuery.isError
      ? { ready: false, issues: [capacityQuery.error?.message ?? t("ClassSetupPage.capacityCheckFailed")] }
      : capacityQuery.data ?? null;
  }

  useAiScreen("class-setup", {
    "classsetup.current_step": { value: `${step}. ${t(STEPS[step - 1][1])}` },
    "classsetup.saved": { value: loading ? "載入中" : String(Boolean(item)) },
    "classsetup.student_count": { value: loading ? "未知" : String(item?.students.length ?? 0) },
    "classsetup.instructor_machine": { value: loading ? "未知" : String(Boolean(item?.instructor_machine)) },
    "classsetup.environment_saved": { value: loading ? "未知" : String(environmentReady) },
    "classsetup.available_environments": { value: templatesLoaded ? String(templates.length) : "未知（尚未成功載入）" },
    "classsetup.step_review": { disabled: busy || !capacity?.ready, disabled_reason: (capacity?.issues ? joinClauses(capacity.issues) : "").slice(0, 300) || null },
  });

  function applyClass(result) {
    const normalized = normalizeClass(result);
    termEditedRef.current = termWasEdited(normalized.term, normalized.start_date ?? normalized.startDate);
    setItem(normalized);
    setWeeks(normalized.weeks);
    setTemplateId(normalized.course_version_id ? String(normalized.course_version_id) : "");
    setForm(createClassScheduleForm(normalized));
  }

  /* 寫入回來的班級：畫面套用，同時寫回快取（班級清單、容量預覽跟著過期） */
  function applySaved(result) {
    classCache.update(result);
    applyClass(result);
  }

  /* 「老師也要一套機器」存回來的班級只更新老師那一套與快取，不重設表單、環境與週次：
     勾選存檔期間老師可能已經切到別的步驟編輯，整份重設會把未存的選擇蓋回後端舊值 */
  function applyInstructorMachine(result) {
    classCache.update(result);
    if (!mountedRef.current) return;
    setItem((current) => (current
      ? { ...current, instructor_machine: result.instructor_machine ?? null }
      : normalizeClass(result)));
  }

  useEffect(() => {
    if (templatesErrorMessage) toast.error(templatesErrorMessage);
  }, [templatesErrorMessage, toast]);

  const createdTemplateId = location.state?.createdTemplateId;

  // 剛建好的環境要等班級載完才幫忙選：班級載入（applyClass）會把選擇重設成已存的環境，
  // 環境清單先回來時先選的會被蓋掉
  const appliedCreatedTemplateRef = useRef(null);
  useEffect(() => {
    if (!createdTemplateId || !templatesLoaded || loading || appliedCreatedTemplateRef.current === createdTemplateId) return;
    const created = templates.find((row) => String(row.id) === String(createdTemplateId));
    if (!created) return;
    appliedCreatedTemplateRef.current = createdTemplateId;
    setTemplateId(String(created.versionId));
    toast.success(t("ClassSetupPage.templatePublishedMsg"));
    // 套用完就從 history state 拿掉，重新整理或按上一頁回來不會再選一次並重跳提示；
    // 其他 state 欄位保留
    const rest = { ...location.state };
    delete rest.createdTemplateId;
    navigate(`${location.pathname}${location.search}`, { replace: true, state: rest });
  }, [createdTemplateId, templates, templatesLoaded, loading, t, toast, navigate, location]);

  useEffect(() => {
    if (!loadedClass) return;
    // 送出建機後學生、環境與課表都鎖定了，精靈不再適用，直接回班級頁。
    // 導走時維持載入畫面（不套用這份班級）：否則會畫出空的精靈，
    // 網址校正再把網址改回第一步，反而蓋掉這次導頁
    if (loadedClass.status && loadedClass.status !== "planning") {
      navigate(`/class-management/${loadedClass.id ?? classId}`, { replace: true });
      return;
    }
    applyClass(loadedClass);
  }, [loadedClass, classId, navigate]);

  // 網址指到還不能去的步驟時，把網址也改成實際顯示的那一步，上一頁／重新整理才不會跳來跳去
  useEffect(() => {
    if (loading || loadError || step === wantedStep) return;
    setParams(classId ? { classId, step: String(step) } : { step: String(step) }, { replace: true });
  }, [loading, loadError, step, wantedStep, classId, setParams]);

  function updateForm(key, value) {
    if (key === "term") termEditedRef.current = true;
    setForm((current) => {
      if (key === "startDate" && !termEditedRef.current) {
        const derived = termForDateString(value);
        if (derived) {
          return { ...current, startDate: value, term: derived };
        }
      }
      return { ...current, [key]: value };
    });
    clearInvalid(key);
  }
  function go(nextStep) {
    if (!mountedRef.current) return;
    setParams(classId ? { classId, step: String(nextStep) } : { step: String(nextStep) });
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  /** 丟掉還沒存的修改，回到後端存的內容 */
  function discardUnsaved() {
    termEditedRef.current = termWasEdited(savedForm.term, savedForm.startDate);
    setForm(savedForm);
    setEmails("");
    setUnregistered([]);
    setTemplateId(savedTemplateId);
    setWeeks(item?.weeks ?? []);
    setInvalidField("");
  }

  // 換步驟不會自動存檔：目前這一步有沒存的修改時先確認，確認後捨棄
  async function switchStep(nextStep) {
    if (busy) return;
    if (nextStep === step) return;
    if (stepDirty[step - 1]) {
      if (!(await confirmLeave())) return;
      discardUnsaved();
    }
    go(nextStep);
  }

  async function leaveTo(path, options) {
    if (busy) return;
    if (!(await confirmLeave())) return;
    navigate(path, options);
  }

  function createTemplate() { navigate(templateBuilderPath(classId)); }
  function pauseSetup() {
    leaveTo("/class-management", {
      state: { message: t("ClassSetupPage.pausedMsg", { name: item?.name ?? t("ClassSetupPage.defaultClassName") }) },
    });
  }

  async function saveBasic() {
    if (!form.name.trim()) { markInvalid("name", nameRef); return false; }
    // 課表還不能存（原因就寫在時段欄位下方）：不送出，把游標帶到時段欄位
    if (scheduleProblem(form)) { focusInvalidField(scheduleRef.current?.querySelector("select")); return false; }
    const payload = classSchedulePayload(form);
    const saved = classId ? await TeachingClassesService.update(classId, payload) : await TeachingClassesService.create(payload);
    if (!mountedRef.current) {
      classCache.update(saved);
      return true;
    }
    applySaved(saved);
    if (!classId) {
      // 沒有 classId 的這筆歷史先換成新班級的第一步再前往第二步：按上一頁回到的是這個班級，
      // 不是網址沒有 classId、畫面卻還是這個班級的表單（那裡按儲存會再建一個重複的班級）
      setParams({ classId: String(saved.id), step: "1" }, { replace: true });
      setParams({ classId: String(saved.id), step: "2" });
    }
    return true;
  }

  function warnRejected(result) {
    const notFound = result.not_found ?? [];
    const invalidRole = result.invalid_role ?? [];
    const problems = joinClauses([
      notFound.length && t("ClassSetupPage.notFoundList", { list: joinList(notFound) }),
      invalidRole.length && t("ClassSetupPage.invalidRoleList", { list: joinList(invalidRole) }),
      ...rosterProblemNotices(result, t),
    ].filter(Boolean));
    toast.warning(t("ClassSetupPage.addedStudentsMsg", { added: result.added, problems }));
  }

  async function saveStudents() {
    const parsed = parseStudentEmails(emails);
    if (!item?.students.length && !parsed.length) { markInvalid("emails", emailsRef); return false; }
    if (parsed.length) {
      const result = await TeachingClassesService.addStudents(classId, parsed);
      applySaved(result.class);
      setUnregistered(invitableEmails(result));
      // 找不到或加不進去（管理員帳號、開這個班的老師本人、不是有效的 Email、停用或待審等不能用的帳號）的
      // 不能默默略過就進下一步：留在輸入框讓老師修正或刪除。
      // 只移除這次送出且成功的信箱，以回應回來時的輸入框為準：送出期間補打的
      // 信箱不在送出清單裡，照原樣留著，不被整份覆寫蓋掉
      const rejected = rejectedRosterEmails(result);
      const rejectedSet = new Set(rejected);
      const added = new Set(parsed.filter((email) => !rejectedSet.has(email)));
      setEmails((current) => parseStudentEmails(current).filter((email) => !added.has(email)).join("\n"));
      if (rejected.length) {
        markInvalid("emails", emailsRef);
        warnRejected(result);
        return false;
      }
    }
    return true;
  }

  async function importCsv() {
    const file = fileRef.current?.files?.[0];
    if (!file) return;
    setBusy(true);
    try {
      const result = await TeachingClassesService.importStudents(classId, file);
      applySaved(result.class);
      const rejected = rejectedRosterEmails(result);
      if (rejected.length) {
        // 加不進去的帳號併進輸入框（保留老師原本打到一半的內容），跟手動貼上走同一套修正流程
        setEmails((current) => [...new Set([...parseStudentEmails(current), ...rejected])].join("\n"));
        setUnregistered((current) => [...new Set([...current, ...invitableEmails(result)])]);
        markInvalid("emails", emailsRef);
        warnRejected(result);
      } else {
        toast.success(t("ClassSetupPage.csvImportedMsg", { count: result.added }));
      }
    } catch (reason) { toast.error(reason?.message ?? t("ClassSetupPage.csvImportFailed")); }
    finally { if (fileRef.current) fileRef.current.value = ""; setBusy(false); }
  }

  /* 學生還沒註冊也要先建機：老師看過找不到的信箱、確認沒打錯，就先加入名單。
     後端替這些信箱留帳號，學生之後用同一個信箱註冊就接手機器 */
  async function inviteUnregistered() {
    const targets = pendingInviteEmails(emails, unregistered);
    if (!targets.length) return;
    setBusy(true);
    try {
      const result = await TeachingClassesService.addStudents(classId, targets, { inviteUnregistered: true });
      applySaved(result.class);
      const left = emailsAfterInvite(emails, targets, result);
      // 以回應回來時的輸入框為準，只移除這次送出且成功的信箱，送出期間補打的留著
      setEmails((current) => emailsAfterInvite(current, targets, result).join("\n"));
      setUnregistered([]);
      const invalidEmail = result.invalid_email ?? [];
      /* 留帳號時剛好撞到別人已註冊、但不能用的帳號（停用、待審等）：跟格式錯誤一樣留在輸入框並說出原因 */
      const unavailable = rosterProblemNotices({ unavailable: result.unavailable }, t);
      if (invalidEmail.length || unavailable.length) {
        markInvalid("emails", emailsRef);
        toast.warning(joinClauses([
          invalidEmail.length
            ? t("UnregisteredInvite.invalidEmailMsg", { count: result.added, list: joinList(invalidEmail) })
            : t("UnregisteredInvite.addedMsg", { count: result.added }),
          ...unavailable,
        ]));
      } else {
        if (!left.length) clearInvalid("emails");
        toast.success(t("UnregisteredInvite.addedMsg", { count: result.added }));
      }
    } catch (reason) { toast.error(reason?.message ?? t("UnregisteredInvite.failed")); }
    finally { setBusy(false); }
  }

  /* 群組匯入只收學生（群組裡常有導師，整批帶進來會替他也建一套機器）。被略過的老師／管理員
     不是打錯的 email，提示一下就好，不塞回輸入框；要讓老師修課就用 Email 或 CSV 指名加入 */
  async function importGroup(group) {
    setBusy(true);
    try {
      const result = await TeachingClassesService.importGroup(classId, group.id);
      applySaved(result.class);
      setShowGroupImport(false);
      const invalidRole = result.invalid_role ?? [];
      /* 停用、待審等不能用的帳號同樣只提示原因 */
      const problems = rosterProblemNotices(result, t);
      if (invalidRole.length || problems.length) {
        const summary = invalidRole.length
          ? t("ClassSetupPage.groupImportedSkippedMsg", { name: group.name, count: result.added, list: joinList(invalidRole) })
          : t("ClassSetupPage.groupImportedMsg", { name: group.name, count: result.added });
        toast.warning(joinClauses([summary, ...problems]));
      } else {
        toast.success(t("ClassSetupPage.groupImportedMsg", { name: group.name, count: result.added }));
      }
    } catch (reason) { toast.error(reason?.message ?? t("ClassSetupPage.groupImportFailed")); }
    finally { setBusy(false); }
  }

  async function removeStudent(student) {
    const name = student.full_name || student.email;
    const ok = await confirm({
      title: t("ClassSetupPage.removeStudentConfirmTitle"),
      message: t("ClassSetupPage.removeStudentConfirmMessage", { name }),
      confirmText: t("ClassSetupPage.removeStudentConfirmBtn"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try { applySaved(await TeachingClassesService.removeStudent(classId, student.id)); }
    catch (reason) { toast.error(reason?.message ?? t("ClassSetupPage.removeStudentFailed")); }
    finally { setBusy(false); }
  }

  async function saveEnvironment() {
    if (!templateId) { toast.warning(t("ClassSetupPage.selectEnvironmentPrompt")); return false; }
    applySaved(await TeachingClassesService.selectCourse(classId, templateId));
    return true;
  }

  async function saveTasks() {
    applySaved(await TeachingClassesService.replaceWeeks(classId, weekPayload(weeks, { publish: publishWeeks })));
    return true;
  }

  async function next() {
    if (busy) return;
    setBusy(true); setInvalidField("");
    try {
      const saved = step === 1 ? await saveBasic() : step === 2 ? await saveStudents() : step === 3 ? await saveEnvironment() : await saveTasks();
      if (saved && step < 5 && !(step === 1 && !classId)) go(step + 1);
    } catch (reason) { toast.error(reason?.message ?? t("ClassSetupPage.saveFailed")); }
    finally { if (mountedRef.current) setBusy(false); }
  }

  async function provision() {
    if (!capacity?.ready) return;
    setBusy(true);
    try {
      const result = await TeachingClassesService.provision(classId);
      /* 送出後狀態變成審核／建機中：先寫進快取，班級頁一進去就是新狀態（不會先閃一下「準備中」）。
         寫入要等取消在途的讀取之後才發生，所以等它寫完再換頁 */
      await classCache.update(result);
      if (!mountedRef.current) {
        toast.success(t("ClassSetupPage.provisionSuccessMsg"));
        return;
      }
      navigate(`/class-management/${result.id}`, { replace: true, state: { message: t("ClassSetupPage.provisionSuccessMsg") } });
    } catch (reason) { toast.error(reason?.message ?? t("ClassSetupPage.provisionFailed")); }
    finally { if (mountedRef.current) setBusy(false); }
  }

  const taskCount = useMemo(() => titledWeekCount(weeks), [weeks]);
  if (loading) return <LoadingState fullPage text={t("ClassSetupPage.restoringText")} />;

  const backButton = <button type="button" className={styles.backBtn} disabled={busy} onClick={() => leaveTo("/class-management")}><MIcon name="arrow_back" size={18} />{t("ClassSetupPage.backToClassManagement")}</button>;

  // 別人的班級（403）、已刪除（404）或網路錯誤：不顯示一份空白表單讓人以為能繼續填
  if (loadError) return <div className={styles.page}>
    <PageHeader title={t("ClassSetupPage.defaultPageTitle")}>{backButton}</PageHeader>
    <section className={styles.card}><EmptyState icon="error_outline" title={t("ClassSetupPage.loadFailedTitle")} description={loadError}
      action={loadRetryable
        ? <button type="button" className={styles.btnSecondary} onClick={() => classQuery.refetch()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button>
        : <button type="button" className={styles.btnSecondary} onClick={() => leaveTo("/class-management")}><MIcon name="arrow_back" size={16} />{t("ClassSetupPage.backToClassManagement")}</button>} /></section>
  </div>;

  const stepLabel = (number) => t(STEPS[number - 1][1]);
  // 摘要的位置窄，只寫各時段的星期與上課時間（「每週二 13:10、週四 09:10」）
  const scheduleShort = item ? describeSchedule(item.schedule_slots, { compact: true }) : t("ClassSetupPage.notCreatedYet");
  // 預估機器跟著第三步目前選的環境即時變動，還沒選就用已存的環境
  const estimateNodes = selectedTemplate?.nodes.length ?? item?.nodes.length ?? 0;
  // 老師自己那一套也會建，要跟第五步容量預檢的台數一致；一位學生都沒有就不會建機，不拿老師那套當預估
  const estimateSets = studentsReady ? item.students.length + (item.instructor_machine ? 1 : 0) : 0;
  const estimatedMachines = estimateSets * estimateNodes;
  const unsavedTemplate = selectedTemplate && templateId !== savedTemplateId ? selectedTemplate : null;
  const draftRows = [
    { step: 1, value: scheduleShort },
    { step: 2, value: studentsReady ? t("ClassSetupPage.studentsCountLabel", { count: item.students.length }) : t("ClassSetupPage.draftStudentsPending") },
    /* 第三步選了環境還沒存：跟「預估機器」一樣即時反映，標「未儲存」，存了才拿掉 */
    { step: 3, value: unsavedTemplate ? t("ClassSetupPage.draftEnvUnsaved", { name: unsavedTemplate.name }) : item?.course_environment?.name ?? t("ClassSetupPage.notSelectedYet") },
    { step: 4, value: savedTaskCount ? t(countedInWeeks(item.weeks) ? "ClassSetupPage.weeksConfiguredCount" : "ClassSetupPage.sessionsConfiguredCount", { done: savedTaskCount, total: item.weeks.length }) : t("ClassSetupPage.summaryOptional") },
  ];
  const progressText = `${t("ClassSetupPage.progressLabel")} ${t("ClassSetupPage.progressCount", { count: provisionReady })}`;

  // 班級草稿摘要：寬的時候固定在右欄，窄的時候收成卡片上方可展開的一列
  const draftPanel = <aside className={styles.draftPanel} aria-label={t("ClassSetupPage.draftTitle")} data-guide="class-setup-draft">
    <button type="button" className={styles.draftToggle} aria-expanded={draftOpen} onClick={() => setDraftOpen((open) => !open)}>
      <span><strong>{t("ClassSetupPage.draftTitle")}</strong><small>{estimatedMachines ? `${progressText} · ${t("ClassSetupPage.draftEstimateShort", { count: estimatedMachines })}` : progressText}</small></span>
      <MIcon name={draftOpen ? "expand_less" : "expand_more"} size={20} />
    </button>
    <div className={`${styles.draftBody} ${draftOpen ? styles.draftBodyOpen : ""}`}>
      <div className={styles.draftHeading}><strong>{t("ClassSetupPage.draftTitle")}</strong><small>{item?.name || form.name.trim() || t("ClassSetupPage.draftNameEmpty")}</small></div>
      <ul className={styles.draftList}>
        {draftRows.map(({ step: number, value }) => {
          const done = doneSteps[number - 1];
          return <li key={number}><button type="button" className={done ? styles.draftDone : styles.draftPending} aria-current={number === step ? "step" : undefined} disabled={busy || number > furthestStep} onClick={() => switchStep(number)}>
            <span><MIcon name={done ? "check" : "radio_button_unchecked"} size={14} /></span>
            <div><strong>{stepLabel(number)}</strong><small>{value}</small></div>
          </button></li>;
        })}
      </ul>
      <dl className={styles.draftFacts}>
        <div><dt>{t("ClassSetupPage.draftEstimateLabel")}</dt><dd>{estimatedMachines ? t("ClassSetupPage.draftEstimateValue", { count: estimatedMachines }) : "—"}</dd></div>
        <div><dt>{t("ClassSetupPage.progressLabel")}</dt><dd>{t("ClassSetupPage.progressCount", { count: provisionReady })}</dd></div>
      </dl>
      {!estimatedMachines && <p className={styles.draftHint}>{t("ClassSetupPage.draftEstimatePending")}</p>}
    </div>
  </aside>;

  /* 第二步標題列右側的計數：貼了 Email 才顯示，0 個不顯示 */
  const pendingEmailCount = parseStudentEmails(emails).length;

  // 每一步都是同一張卡片：標題、內容、底部按鈕列。按鈕列在內容比畫面長時會貼住畫面底部
  const footer = <footer className={`${styles.cardFooter} ${step === 5 ? styles.cardFooterStatic : footerStuck ? styles.cardFooterStuck : ""}`}>
    <button type="button" className={`${styles.btnSecondary} ${styles.footerPrev} ${step === 1 ? styles.keepSpace : ""}`} disabled={busy} onClick={() => switchStep(step - 1)}>{t("ClassSetupPage.prevStepBtn")}</button>
    <div className={styles.footerEnd}>
      {step === 3 && !templateId && templatesLoaded && <em className={styles.footerHint}><MIcon name="info" size={16} />{templates.length === 0 ? t("ClassSetupPage.needCreateTemplateHint") : t("ClassSetupPage.selectTemplateHint")}</em>}
      {step < 5 && <button type="button" className={`${styles.btnPrimary} ${styles.footerNext}`} data-guide="class-setup-next" disabled={busy || (step === 3 && !templateId)} onClick={next}>{busy ? t("ClassSetupPage.savingBtn") : t("ClassSetupPage.saveAndNextBtn")}<MIcon name="arrow_forward" size={16} /></button>}
      {step === 5 && <>
        {missingSteps.length > 0
          ? <button type="button" className={`${styles.btnSecondary} ${styles.footerNext}`} disabled={busy} onClick={() => switchStep(missingSteps[0])}>{t("ClassSetupPage.goToStepBtn", { step: stepLabel(missingSteps[0]) })}</button>
          : <button type="button" className={`${styles.btnSecondary} ${styles.footerNext}`} disabled={busy} onClick={() => leaveTo(`/class-management/${classId}`)}>{t("ClassSetupPage.saveDraftLaterBtn")}</button>}
        <button type="button" className={`${styles.btnPrimary} ${styles.footerNext}`} data-guide="class-setup-provision" disabled={!capacity?.ready || busy} onClick={provision}><MIcon name="rocket_launch" size={17} />{busy ? t("ClassSetupPage.submittingBtn") : t("ClassSetupPage.finishAndSubmitBtn")}</button>
      </>}
    </div>
  </footer>;

  return <div className={styles.page}>
    <PageHeader title={item?.name || t("ClassSetupPage.defaultPageTitle")}>{backButton}</PageHeader>

    <section className={styles.stepperBar} data-guide="class-setup-stepper">
      <Stepper
        ariaLabel={t("ClassSetupPage.stepperAriaLabel")}
        steps={STEPS.map(([key, labelKey], index) => ({ key, label: t(labelKey), done: doneSteps[index], disabled: busy || index + 1 > furthestStep }))}
        activeKey={STEPS[step - 1]?.[0]}
        onSelect={(key) => switchStep(STEPS.findIndex(([k]) => k === key) + 1)}
      />
    </section>

    {/* 第五步本身就是總覽，不另外放摘要欄 */}
    <div className={`${styles.workspace} ${step < 5 ? styles.workspaceSplit : ""}`}>
      <section className={styles.card}>
        {step === 1 && <>
          <div className={styles.sectionHeader}><div><h2>{t("ClassSetupPage.step1Title")}</h2><p>{t("ClassSetupPage.step1Desc")}</p></div></div>
          <div className={styles.formGrid} data-guide="class-setup-basic">
            <label className={styles.full}><span>{t("ClassSetupPage.fieldClassName")}</span><input ref={nameRef} className={invalidField === "name" ? styles.fieldInvalid : undefined} aria-invalid={invalidField === "name"} value={form.name} disabled={busy} onChange={(event) => updateForm("name", event.target.value)} placeholder={t("ClassSetupPage.classNamePlaceholder")} autoFocus /></label>
            <label className={styles.full}><span>{t("ClassSetupPage.fieldLocation")}</span><input value={form.location} disabled={busy} onChange={(event) => updateForm("location", event.target.value)} placeholder={t("ClassSetupPage.locationPlaceholder")} /></label>
            <label><span>{t("ClassSetupPage.fieldStartDate")}</span><input type="date" value={form.startDate} disabled={busy} onChange={(event) => updateForm("startDate", event.target.value)} /></label>
            <label><span>{t("ClassSetupPage.fieldEndDate")}</span><input type="date" value={form.endDate} disabled={busy} onChange={(event) => updateForm("endDate", event.target.value)} /></label>
            <label><span>{t("ClassSetupPage.fieldTerm")}</span><input value={form.term} disabled={busy} onChange={(event) => updateForm("term", event.target.value)} /></label>
            <ScheduleSlotsField ref={scheduleRef} form={form} onChange={setForm} disabled={busy} />
            <Disclosure className={styles.advanced} bodyClassName={styles.advancedGrid} data-guide="class-setup-advanced" icon="tune" label={t("ClassSetupPage.advancedSettings")}><label><span>{t("ClassSetupPage.fieldBootLead")}</span><select value={form.bootLeadMinutes} disabled={busy} onChange={(event) => updateForm("bootLeadMinutes", Number(event.target.value))}>{BOOT_LEAD_OPTIONS.map((minutes) => <option key={minutes} value={minutes}>{minutes === 0 ? t("ClassSetupPage.bootLeadOnTime") : t("ClassSetupPage.bootLeadMinutesOption", { minutes })}</option>)}</select></label><label><span>{t("ClassSetupPage.fieldShutdownGrace")}</span><select value={form.shutdownGraceMinutes} disabled={busy} onChange={(event) => updateForm("shutdownGraceMinutes", Number(event.target.value))}>{SHUTDOWN_GRACE_OPTIONS.map((minutes) => <option key={minutes} value={minutes}>{minutes === 0 ? t("ClassSetupPage.shutdownGraceImmediate") : t("ClassSetupPage.shutdownGraceMinutesOption", { minutes })}</option>)}</select></label></Disclosure>
          </div>
        </>}

        {step === 2 && <>
          <div className={styles.sectionHeader}><div><h2>{t("ClassSetupPage.step2Title")}</h2><p>{t("ClassSetupPage.step2Desc")}</p></div></div>
          <div className={styles.studentBody}>
            <label data-guide="class-setup-emails"><span className={styles.fieldLabelRow}>{t("ClassSetupPage.fieldStudentEmails")}{pendingEmailCount > 0 && <small>{t("ClassSetupPage.pendingEmailsCount", { count: pendingEmailCount })}</small>}</span><textarea ref={emailsRef} className={invalidField === "emails" ? styles.fieldInvalid : undefined} aria-invalid={invalidField === "emails"} rows={8} value={emails} readOnly={busy} onChange={(event) => { setEmails(event.target.value); clearInvalid("emails"); }} placeholder={"student01@example.edu\nstudent02@example.edu"} autoFocus /></label>
            <UnregisteredInvite emails={pendingInviteEmails(emails, unregistered)} busy={busy} onInvite={inviteUnregistered} />
            <div className={styles.studentTools}>
              <input ref={fileRef} className={styles.hiddenFileInput} type="file" accept=".csv,text/csv" onChange={importCsv} tabIndex={-1} aria-hidden="true" />
              <button type="button" className={styles.btnSecondary} data-guide="class-setup-csv" disabled={busy} onClick={() => fileRef.current?.click()}><MIcon name="upload" size={16} />{t("ClassSetupPage.importCsvBtn")}</button>
              <button type="button" className={styles.btnSecondary} data-guide="class-setup-group-import" disabled={busy} onClick={() => setShowGroupImport(true)}><MIcon name="groups" size={16} />{t("ClassSetupPage.importGroupBtn")}</button>
            </div>
            <div className={styles.roster} data-guide="class-setup-roster">
              <div className={styles.rosterHead}><strong>{t("ClassSetupPage.currentStudentsLabel")}</strong><span>{t("ClassSetupPage.studentsCountLabel", { count: item?.students.length ?? 0 })}</span></div>
              <p className={styles.rosterHint}>{item?.students.length ? t("ClassSetupPage.canAddMoreStudents") : t("ClassSetupPage.needAtLeastOneStudent")}</p>
              {item?.students.length > 0 && <ul className={styles.studentList}>
                {item.students.map((student) => {
                  const name = student.full_name || student.email;
                  return <li key={student.id}>
                    {/* 還沒註冊的學生（老師先加入名單的）：第二行註明，機器照樣會建 */}
                    <div><strong>{name}</strong>{student.registered === false
                      ? <small title={t("UnregisteredInvite.badgeHint")}>{student.full_name ? `${student.email} · ${t("UnregisteredInvite.badge")}` : t("UnregisteredInvite.badge")}</small>
                      : student.full_name && <small>{student.email}</small>}</div>
                    <button type="button" className={styles.iconBtnDanger} disabled={busy} aria-label={t("ClassSetupPage.removeStudentAria", { name })} onClick={() => removeStudent(student)}><MIcon name="person_remove" size={17} /></button>
                  </li>;
                })}
              </ul>}
            </div>
          </div>
          {/* 老師自己那一套：建立班級時預設就有，跟移除學生一樣改了立刻存，不必按「儲存並下一步」 */}
          <InstructorMachineToggle className={styles.instructorRow} classId={classId} enabled={Boolean(item?.instructor_machine)} disabled={busy} onChanged={applyInstructorMachine} />
        </>}

        {step === 3 && <>
          <div className={styles.sectionHeader}><div><h2>{t("ClassSetupPage.step3Title")}</h2><p>{t("ClassSetupPage.step3Desc")}</p></div></div>
          {!templatesLoaded ? (
            templatesLoadError ? (
              <EmptyState
                icon="error_outline"
                title={templatesErrorMessage}
                action={
                  <button type="button" className={styles.btnSecondary} disabled={busy} onClick={() => retryTemplates()}>
                    <MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}
                  </button>
                }
              />
            ) : (
              <LoadingState text={t("ClassSetupPage.loadingTemplates")} />
            )
          ) : templates.length > 0 ? (
            <div className={`${shared.envChoices} ${styles.envList}`} data-guide="class-setup-env-list">
              {templates.map((candidate) => (
                <EnvironmentChoice
                  key={candidate.versionId}
                  candidate={candidate}
                  selected={String(candidate.versionId) === String(templateId)}
                  disabled={busy}
                  onSelect={() => setTemplateId(String(candidate.versionId))}
                />
              ))}
            </div>
          ) : (
            <EmptyState
              icon="view_quilt"
              title={t("ClassSetupPage.noPublishedTemplatesTitle")}
              action={
                <button type="button" className={styles.btnPrimary} disabled={busy} onClick={createTemplate}>
                  <MIcon name="add" size={16} />{t("ClassSetupPage.createTemplateNowBtn")}
                </button>
              }
            />
          )}

          {/* 找不到合適範本是例外，放在清單後面當出口，不要擋在選擇之前：只佔一行（問句＋兩個文字連結），
              右側淡色註明離開不會遺失資料。一個模板都沒有時上面的空狀態已經給了建立入口，這行就不出現 */}
          {templates.length > 0 && <div className={styles.templatePause} data-guide="class-setup-template-pause">
            <span>{t("ClassSetupPage.noSuitableTemplateTitle")}</span>
            <button type="button" className={styles.linkBtn} disabled={busy} onClick={createTemplate}>
              <MIcon name="add" size={16} />{t("ClassSetupPage.createNewTemplateBtn")}
            </button>
            <span className={styles.templatePauseDot} aria-hidden="true">·</span>
            <button type="button" className={styles.linkBtn} disabled={busy} onClick={pauseSetup}>{t("ClassSetupPage.saveForLaterBtn")}</button>
            <small><MIcon name="cloud_done" size={14} />{t("ClassSetupPage.noDataLossHint")}</small>
          </div>}
        </>}

        {step === 4 && <>
          <div className={styles.sectionHeader}><div><h2>{t("ClassSetupPage.step4Title")}</h2><p>{t("ClassSetupPage.step4Desc")}</p></div><em>{t(countedInWeeks(weeks) ? "ClassSetupPage.weeksConfiguredCount" : "ClassSetupPage.sessionsConfiguredCount", { done: taskCount, total: weeks.length })}</em></div>
          <label className={styles.publishToggle} data-guide="class-setup-publish-weeks"><input type="checkbox" checked={publishWeeks} disabled={busy} onChange={(event) => setPublishWeeks(event.target.checked)} /><div><strong>{t("ClassSetupPage.publishWeeksLabel")}</strong><small>{t("ClassSetupPage.publishWeeksHint")}</small></div></label>
          <div className={styles.weekList} data-guide="class-setup-weeks">{weeks.map((week, index) => <label key={week.id ?? week.session_date}>
            <span><strong>{meetingLabel(week)}</strong><small>{formatClassDay(week.session_date)}</small></span>
            {/* 範例只放第一週，18 列都重複同一句反而像是已經填好的內容 */}
            <input value={week.title ?? ""} maxLength={255} disabled={busy} onChange={(event) => setWeeks((current) => current.map((row, rowIndex) => rowIndex === index ? { ...row, title: event.target.value } : row))} placeholder={index === 0 ? t("ClassSetupPage.weekTitlePlaceholder") : undefined} />
          </label>)}</div>
        </>}

        {step === 5 && <>
          <div className={styles.sectionHeader}><div><h2>{t("ClassSetupPage.step5Title")}</h2><p>{t("ClassSetupPage.step5Desc")}</p></div></div>
          <div className={styles.readiness} data-guide="class-setup-readiness">
            <span className={`${styles.readyIcon} ${!missingSteps.length && capacity?.ready ? styles.readyIconOk : ""} ${!missingSteps.length && !capacity ? styles.readyIconBusy : ""}`}><MIcon name={missingSteps.length ? "pending_actions" : capacity?.ready ? "check" : "hourglass_top"} size={22} /></span>
            <div>
              <span>{progressText}</span>
              <h3>{missingSteps.length ? t("ClassSetupPage.capacityMissingTitle") : capacity ? capacity.ready ? t("ClassSetupPage.capacityReady") : t("ClassSetupPage.capacityNotReady") : t("ClassSetupPage.capacityChecking")}</h3>
              <p>{missingSteps.length
                ? t("ClassSetupPage.capacityMissingDetail", { list: joinList(missingSteps.map(stepLabel)) })
                : capacity?.ready ? t("ClassSetupPage.capacitySummary", { machines: capacity.machine_count, ips: capacity.ip_count }) : capacity?.issues ? joinClauses(capacity.issues) : t("ClassSetupPage.capacityCheckingDetail")}</p>
            </div>
            {capacity?.ready && <div className={styles.capacityFacts}>
              <div><span>{t("ClassSetupPage.capacityFactMachines")}</span><strong>{capacity.machine_count}</strong></div>
              <div><span>CPU</span><strong>{capacity.cpu_cores}</strong></div>
              <div><span>RAM</span><strong>{mbToGb(capacity.memory_mb)} GB</strong></div>
              <div><span>{t("ClassSetupPage.capacityFactDisk")}</span><strong>{capacity.disk_gb} GB</strong></div>
              <div><span>{t("ClassSetupPage.capacityFactIps")}</span><strong>{capacity.ip_count}</strong></div>
            </div>}
            {/* 判定是逐節點比的：只看全班合計會覺得「明明夠」，所以列出每台的需要／可用 */}
            {capacityNodeRows(capacity?.placement_plan).length > 0 && <div className={styles.capacityNodes}>
              <span className={styles.capacityNodesTitle}>{t("ClassSetupPage.capacityByNodeTitle")}</span>
              {capacityNodeRows(capacity.placement_plan).map((row) => <div key={row.node} className={styles.capacityNodeRow}>
                <strong>{row.node}</strong>
                <span>{t("ClassSetupPage.capacityNodeMachines", { count: row.machines })}</span>
                <span className={row.shortCpu ? styles.capacityShort : ""}>{t("ClassSetupPage.capacityNodeCpu", { need: row.cpuNeed, available: row.cpuAvailable })}</span>
                <span className={row.shortMemory ? styles.capacityShort : ""}>{t("ClassSetupPage.capacityNodeRam", { need: row.memoryNeed, available: row.memoryAvailable })}</span>
              </div>)}
            </div>}
          </div>
          <div className={styles.summaryList} data-guide="class-setup-summary">
            <SummaryLine done={Boolean(item)} label={t("ClassSetupPage.summaryLabelSchedule")} value={item ? `${formatClassDay(item.start_date)} ${t("ClassSetupPage.scheduleDateTo")} ${formatClassDay(item.end_date)} · ${scheduleShort}` : t("ClassSetupPage.notCreatedYet")} onOpen={() => switchStep(1)} disabled={busy} />
            <SummaryLine done={studentsReady} label={t("ClassSetupPage.summaryLabelStudents")} value={t("ClassSetupPage.studentsCountLabel", { count: item?.students.length ?? 0 })} onOpen={() => switchStep(2)} disabled={busy} />
            <SummaryLine done={environmentReady} label={t("ClassSetupPage.summaryLabelEnvironment")} value={item?.course_environment ? t("ClassSetupPage.envSummaryValue", { name: item.course_environment.name, count: item.nodes.length }) : t("ClassSetupPage.notSelectedYet")} onOpen={() => switchStep(3)} disabled={busy} />
            <SummaryLine done={savedTaskCount > 0} optional label={t("ClassSetupPage.summaryLabelTasks")} value={t(countedInWeeks(item?.weeks) ? "ClassSetupPage.weeksSetSummary" : "ClassSetupPage.sessionsSetSummary", { done: savedTaskCount, total: item?.weeks.length ?? 0, visible: visibleWeekCount(item?.weeks ?? []) })} onOpen={() => switchStep(4)} disabled={busy} />
          </div>
        </>}

        {footer}
        <div ref={footerSentinelRef} className={styles.footerSentinel} aria-hidden="true" />
      </section>

      {step < 5 && draftPanel}
    </div>

    {groupImportDialog.open && <GroupImportDialog closing={groupImportDialog.closing} busy={busy} onClose={() => setShowGroupImport(false)} onImport={importGroup} />}
  </div>;
}
