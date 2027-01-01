import { memo, useCallback, useContext, useEffect, useId, useMemo, useRef, useState } from "react";
import { Background, BackgroundVariant, Controls, Panel, ReactFlow, useNodesState } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import LoadingState from "../../../components/LoadingState/LoadingState";
import ActionMenu from "../../../components/ActionMenu/ActionMenu";
import MIcon from "../../../components/MIcon";
import PageHeader from "../../../components/PageHeader/PageHeader";
import EmptyState from "../../../components/EmptyState/EmptyState";
import Modal from "../../../components/Modal/Modal";
import FileDropzone from "../../../components/FileDropzone/FileDropzone";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import ClassroomWatchDialog from "../../../components/Classroom/ClassroomWatchDialog";
import TerminalDialog from "../../personal/resources/TerminalDialog";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useAuth } from "../../../contexts/AuthContext";
import { useUnsavedChangesOptional } from "../../../contexts/UnsavedChangesContext";
import { useToast } from "../../../hooks/useToast";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import { useLoadError, useQueryView } from "../../../hooks/useQueryLoadState";
import useRouteMessageToast from "../../../hooks/useRouteMessageToast";
import { ClassroomService } from "../../../services/classroom";
import { courseNodeHasUsableSource } from "../../../services/courseEnvironments";
import { batchOutcomeCounts, ResourcesService, withBatchUnknownNotice } from "../../../services/resources";
import { TeachingClassesService } from "../../../services/teachingClasses";
import { useClassBroadcastSourcesQuery, useClassroomCacheUpdater, useClassroomSessionsQuery } from "../../../queries/classroom";
import { usePublishedCourseEnvironmentsQuery } from "../../../queries/courseEnvironments";
import {
  useClassCapacityPreviewQuery,
  useClassProvisionStatusQuery,
  useClassResourceUsageQuery,
  useTeachingClassCacheUpdater,
  useTeachingClassQuery,
} from "../../../queries/teachingClasses";
import { formatDate } from "../../../utils/formatDate";
import { isAdminUser } from "../../../utils/roles";
import ClassCreateDialog from "./ClassCreateDialog";
import { lateJoinAllowance, lateJoinRowState, provisionPolling } from "./lateJoin";
import InstructorMachineToggle from "../InstructorMachineToggle";
import UnregisteredInvite, { UnregisteredBadge } from "../UnregisteredInvite";
import { emailsAfterInvite, invitableEmails, pendingInviteEmails, rosterProblemNotices } from "../rosterInvite";
import EnvironmentChoice from "../EnvironmentChoice";
import GroupImportDialog from "../GroupImportDialog";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { focusInvalidField } from "../../../utils/focusField";
import {
  machineRuntimeState,
  mergeResourceUsageByVmid,
  RESOURCE_METRICS,
  usageForMetric,
} from "./classHeatmapUsage";
import styles from "../CourseOperations.module.scss";
import fwStyles from "../../network/firewall/FirewallPage.module.scss";
import GatewayNode from "../../network/firewall/nodes/GatewayNode";
import NodeHandles from "../../network/firewall/nodes/NodeHandles";
import ConnectionEdge from "../../network/firewall/edges/ConnectionEdge";
import ConnectionDetailPanel from "../../network/firewall/ConnectionDetailPanel";
import { routeEdges } from "../../network/firewall/utils/buildFlow";
import { applyMoves, settleDraggedNodes } from "../../network/firewall/utils/nodeSpacing";
import { joinClauses, joinList, joinSentence } from "../../../utils/joinList";
import { countedInWeeks, currentMeeting, meetingLabel } from "../../../utils/classSchedule";
import { runBatch } from "../../../utils/runBatch";
import DataToolbar from "../../../components/DataToolbar/DataToolbar";
import BatchBar, { BatchAction } from "../../../components/DataToolbar/BatchBar";
import SelectCheckbox from "../../../components/DataToolbar/SelectCheckbox";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import useRowSelection from "../../../hooks/useRowSelection";
import ClassWorkflowStepper from "./ClassWorkflowStepper";
import { CLASS_WORKFLOW_TABS as TABS, POST_ACTIVE_TABS } from "./classWorkflowTabs";
import { uploadSequentially } from "../../../utils/uploadSequentially";
import { mergeUnsavedWeekEdits } from "./weeklyEdits";
import { runWeeklyWrite, useWeeklyWrites, WEEKLY_SAVE } from "./weeklyWriteQueue";
import { classSubtitle, isWeekVisible, parseStudentEmails, visibleWeekCount, weekFilesPayload } from "../classWeeks";
import { environmentSpecs } from "../nodeSpecs";
import { INTERNET_KEY } from "../../../components/ConnectionDialog/intents";
import { ThemeContext } from "../../../contexts/ThemeContext";
import { frozenTopologyLayout, normalizePublication, peerDetailPort, peerEdgeLabel, publicationDetailPort, publicationLabel } from "../courseTopology";
import { mbToGb } from "../capacityFormat";

const JOB_STATUS_KEYS = {
  pending_review: "ClassWorkspacePage.jobStatusPendingReview", approved: "ClassWorkspacePage.jobStatusApproved", pending: "ClassWorkspacePage.jobStatusPending",
  running: "ClassWorkspacePage.jobStatusRunning", completed: "ClassWorkspacePage.jobStatusCompleted", failed: "ClassWorkspacePage.jobStatusFailed",
  rejected: "ClassWorkspacePage.jobStatusRejected", cancelled: "ClassWorkspacePage.jobStatusCancelled",
};

function normalizeClass(item) {
  return {
    ...item,
    id: String(item.id),
    startDate: item.start_date,
    endDate: item.end_date,
    bootLeadMinutes: item.boot_lead_minutes,
    shutdownGraceMinutes: item.shutdown_grace_minutes,
    nodes: item.machine_nodes ?? [],
    weeks: (item.weeks ?? []).map((week) => ({
      ...week,
      id: String(week.id),
      week: week.week_number,
      date: week.session_date,
      files: (week.files ?? []).map((file) => typeof file === "string" ? { filename: file } : file),
    })),
    students: (item.students ?? []).map((student) => ({ ...student, id: String(student.id), machines: student.machines ?? [] })),
    /* 老師自己那套機器（不在學生名單裡，但一樣算機器數、一樣能整班開關機） */
    instructorMachine: item.instructor_machine ? { ...item.instructor_machine, machines: item.instructor_machine.machines ?? [] } : null,
    jobs: item.provision_jobs ?? [],
    topologyEdges: item.topology_edges ?? [],
    nodePositions: item.node_positions ?? {},
    publications: item.publications ?? [],
    readyMachines: item.ready_machines ?? 0,
    totalMachines: item.total_machines ?? 0,
    /* 可以上課後補加學生的上限與全班已補加人數（班級詳情才有；管理員不受上限限制） */
    lateJoin: { limit: item.late_join?.limit ?? 0, used: item.late_join?.used ?? 0 },
    archivedAt: item.archived_at,
    reclaimRequestedAt: item.reclaim_requested_at,
    resourcesReclaimedAt: item.resources_reclaimed_at,
  };
}

const EMPTY = Object.freeze([]);
const EMPTY_USAGE = Object.freeze({});
/* 審核／建機中追進度的間隔；每五輪（15 秒）才請後端把建機結果寫回班級（reconcile 會實際呼叫 PVE） */
const PROVISION_POLL_MS = 3000;
const PROVISION_RECONCILE_EVERY = 5;
const BUILDING_STATUSES = ["pending_review", "provisioning"];
/* 班級還沒載入時不輪詢 */
const NOT_POLLING = Object.freeze({ poll: false, reconcile: false });
/* 熱力圖每 10 秒更新 */
const USAGE_POLL_MS = 10_000;

/* 用量依 vmid 建索引；沒變的那台沿用同一個物件，熱力圖格子才不會每輪都重畫 */
function selectUsageByVmid(response) {
  return mergeResourceUsageByVmid({}, response?.items ?? []);
}

function ExtendDialog({ item, closing, busy, onClose, onExtend }) {
  const { t } = useTranslation("teaching");
  const [endDate, setEndDate] = useState(item.endDate);
  /* 外框（portal、遮罩、Esc、焦點、捲動鎖）交給共用 Modal；標題列與按鈕列沿用班級對話框的版型（bare） */
  return <Modal bare size="sm" className={`${styles.createDialog} ${styles.extendDialog}`} closing={closing} onClose={onClose} busy={busy} aria-labelledby="extend-class-title">
    <header className={styles.createDialogHeader}>
      <h2 id="extend-class-title">{t("ClassWorkspacePage.extendDialogTitle")}</h2>
      <button type="button" className={styles.dialogClose} aria-label={t("ClassWorkspacePage.closeAriaLabel")} disabled={busy} onClick={onClose}><MIcon name="close" size={19} /></button>
    </header>
    <form onSubmit={(event) => { event.preventDefault(); onExtend(endDate); }}>
      <div className={styles.createDialogBody}>
        <div className={styles.compactFormSection}>
          <p className={styles.dialogNote}>{t("ClassWorkspacePage.extendDialogDesc", { endDate: item.endDate })}</p>
          <label className={styles.field}>
            <span>{t("ClassWorkspacePage.extendDateLabel")}</span>
            <input type="date" min={item.endDate} value={endDate} onChange={(event) => setEndDate(event.target.value)} autoFocus />
          </label>
        </div>
      </div>
      <footer className={styles.createDialogFooter}>
        <button type="button" className={styles.btnSecondary} disabled={busy} onClick={onClose}>{t("ClassWorkspacePage.cancelBtn")}</button>
        <button type="submit" className={styles.btnPrimary} disabled={busy || endDate <= item.endDate}>{busy ? t("ClassWorkspacePage.processingLabel") : t("ClassWorkspacePage.extendBtn")}</button>
      </footer>
    </form>
  </Modal>;
}

/* 班級要建幾套機器：每位學生一套，老師自己那一套（有的話）也算 */
function machineSetCount(item) {
  return item.students.length + (item.instructorMachine ? 1 : 0);
}

function machineSummary(item, t) {
  if (item.status === "planning") {
    if (!item.course_environment || !item.nodes.length) return t("ClassWorkspacePage.machineSummaryNoEnv");
    return t("ClassWorkspacePage.machineSummaryPlanned", { total: machineSetCount(item) * item.nodes.length });
  }
  return t("ClassWorkspacePage.machineSummaryReady", { ready: item.readyMachines, total: item.totalMachines });
}

export function Overview({
  item,
  template,
  onProvision,
  onNavigate,
  onRetry,
  onReset,
  onReclaim,
  provisioning,
  recovering,
  lifecycleBusy,
}) {
  const { t } = useTranslation("teaching");
  const studentsReady = item.students.length > 0;
  const machinesReady = Boolean(item.course_environment) && item.nodes.length > 0;
  const completed = [studentsReady, machinesReady].filter(Boolean).length;
  const canProvision = completed === 2 && item.status === "planning";
  /* 容量預檢：可以送出建機時才問後端；改了學生、環境（寫入時快取會標成過期）就重新檢查。
     重新檢查期間沿用上一份結果，但送出鈕先鎖住 */
  const capacityQuery = useClassCapacityPreviewQuery(item.id, { enabled: canProvision });
  const capacityLoading = canProvision && capacityQuery.isFetching;
  let capacity = null;
  if (canProvision && capacityQuery.isError) {
    capacity = { ready: false, issues: [capacityQuery.error?.message ?? t("ClassWorkspacePage.capacityCheckFailedFallback")] };
  } else if (canProvision) {
    capacity = capacityQuery.data ?? null;
  }
  const now = new Date();
  const today = new Intl.DateTimeFormat("en-CA", { timeZone: item.timezone, year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
  const clock = new Intl.DateTimeFormat("en-GB", { timeZone: item.timezone, hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(now);
  // 一週可以上好幾次、一天也可以有兩段：顯示哪一個課次的規則在 currentMeeting
  const currentWeek = currentMeeting(item.weeks, today, clock);
  const weekLabel = currentWeek?.date === today ? t("ClassWorkspacePage.weekLabelThisWeek") : currentWeek?.date > today ? t("ClassWorkspacePage.weekLabelNextSession") : currentWeek && currentWeek === item.weeks.at(-1) && today > currentWeek.date ? t("ClassWorkspacePage.weekLabelLastWeek") : t("ClassWorkspacePage.weekLabelCurrentWeek");
  // 建置完成後，checklist 與建機工作只是把狀態面板已經說過的話再說兩次；
  // 一直留著會讓概覽的焦點散掉，只在還沒定案時顯示。
  const settled = ["active", "archived"].includes(item.status);
  const showChecklist = !settled;
  const showJobs = item.jobs.length > 0 && !settled;
  const setupItems = [
    [studentsReady, t("ClassWorkspacePage.fieldStudentsLabel"), studentsReady ? t("ClassWorkspacePage.studentsCountLabel", { count: item.students.length }) : t("ClassWorkspacePage.noStudentsYet")],
    [machinesReady, t("ClassWorkspacePage.fieldMachinesLabel"), machinesReady ? t("ClassWorkspacePage.machinesReadyValue", { name: template?.name ?? t("ClassWorkspacePage.appliedEnvFallback"), count: item.nodes.length }) : t("ClassWorkspacePage.noEnvSelected")],
  ];
  let title = t("ClassWorkspacePage.remainingSetupTitle", { count: 2 - completed });
  let description = t("ClassWorkspacePage.defaultDesc");
  let actionLabel = studentsReady ? t("ClassWorkspacePage.chooseEnvBtn") : t("ClassWorkspacePage.addStudentsBtn");
  let actionIcon = studentsReady ? "account_tree" : "person_add";
  let action = () => onNavigate(studentsReady ? "machines" : "students");
  let actionDisabled = false;
  let secondaryAction = null;
  if (canProvision) {
    title = capacityLoading ? t("ClassWorkspacePage.capacityFullCheckingTitle") : capacity?.ready ? t("ClassWorkspacePage.capacityReadyTitle") : t("ClassWorkspacePage.capacityNotReadyTitle");
    description = capacity
      ? t("ClassWorkspacePage.capacityDetailDesc", { machines: capacity.machine_count, cpu: capacity.cpu_cores, memory: mbToGb(capacity.memory_mb), disk: capacity.disk_gb, ips: capacity.ip_count })
      : t("ClassWorkspacePage.noCapacityDesc", { students: item.students.length, nodes: item.nodes.length });
    if (capacity?.issues?.length) description = joinClauses(capacity.issues);
    actionLabel = provisioning ? t("ClassWorkspacePage.submittingLabel") : t("ClassWorkspacePage.confirmSubmitBtn");
    actionIcon = "rocket_launch";
    action = onProvision;
    actionDisabled = capacityLoading || !capacity?.ready;
  } else if (item.status === "pending_review") {
    title = t("ClassWorkspacePage.pendingReviewTitle"); description = t("ClassWorkspacePage.pendingReviewDesc"); actionLabel = "";
  } else if (item.status === "provisioning") {
    title = t("ClassWorkspacePage.provisioningTitle"); description = t("ClassWorkspacePage.provisioningDesc"); actionLabel = "";
  } else if (item.status === "partial_failed") {
    title = t("ClassWorkspacePage.partialFailedTitle");
    description = t("ClassWorkspacePage.partialFailedDesc");
    actionLabel = recovering ? t("ClassWorkspacePage.processingLabel") : t("ClassWorkspacePage.retryFailedBtn");
    actionIcon = "refresh";
    action = onRetry;
    actionDisabled = recovering;
    secondaryAction = item.readyMachines === 0 ? onReset : null;
  } else if (item.status === "active") {
    // 機器就緒數由下方機器列顯示、課堂監看在步驟列，狀態卡只說班級已就緒
    title = t("ClassWorkspacePage.classReadyTitle"); description = ""; actionLabel = "";
  } else if (item.status === "archived") {
    title = t("ClassWorkspacePage.classEndedTitle");
    description = item.resourcesReclaimedAt
      ? t("ClassWorkspacePage.archivedReclaimedDesc")
      : t("ClassWorkspacePage.archivedNotReclaimedDesc");
    actionLabel = item.resourcesReclaimedAt
      ? ""
      : lifecycleBusy ? t("ClassWorkspacePage.processingLabel") : t("ClassWorkspacePage.retryReclaimBtn");
    actionIcon = "refresh";
    action = onReclaim;
    actionDisabled = lifecycleBusy;
  }
  return <div className={styles.stack}>
    <section className={styles.readinessPanel} data-guide="class-overview-status">
      <div className={styles.setupSummary}>
        <span className={styles.setupSummaryIcon}><MIcon name={item.status === "active" ? "check" : item.status === "partial_failed" ? "error_outline" : "assignment"} size={22} /></span>
        <div>{!settled && <span>{t("ClassWorkspacePage.setupProgressLabel", { completed })}</span>}<h2>{title}</h2>{description && <p>{description}</p>}</div>
        {actionLabel && <div className={styles.setupActions}>{secondaryAction && <button type="button" className={styles.btnSecondary} disabled={recovering} onClick={secondaryAction}>{t("ClassWorkspacePage.unlockAndEditBtn")}</button>}<button type="button" className={styles.btnPrimary} disabled={provisioning || actionDisabled} onClick={action}><MIcon name={actionIcon} size={17} />{actionLabel}</button></div>}
      </div>
      {showChecklist && <div className={styles.setupChecklist}>{setupItems.map(([done, label, note]) => <div key={label} className={done ? styles.setupItemDone : styles.setupItemTodo}><span><MIcon name={done ? "check" : "radio_button_unchecked"} size={17} /></span><div><strong>{label}</strong><small>{note}</small></div><em>{done ? t("ClassWorkspacePage.doneLabel") : t("ClassWorkspacePage.pendingLabel")}</em></div>)}</div>}
      {showJobs && <div className={styles.jobGrid}>{item.jobs.map((job, index) => <article key={job.id}><span>{t("ClassWorkspacePage.nodeIndexLabel", { index: index + 1 })}</span><strong>{JOB_STATUS_KEYS[job.status] ? t(JOB_STATUS_KEYS[job.status]) : job.status}</strong><small>{t("ClassWorkspacePage.jobResultSummary", { done: job.done, total: job.total, failed: job.failed_count })}</small></article>)}</div>}
    </section>
    <div className={styles.overviewDetailGrid}>
      <section className={styles.overviewInfoCard} data-guide="class-overview-week">
        <div className={styles.overviewCardHeader}><h2>{weekLabel}</h2><button type="button" onClick={() => onNavigate("weekly")}>{t("ClassWorkspacePage.viewAllWeeksBtn")}<MIcon name="arrow_forward" size={15} /></button></div>
        {currentWeek ? <div className={styles.currentWeekSummary}><div><span>{meetingLabel(currentWeek)}</span><strong>{currentWeek.title || t("ClassWorkspacePage.noTopicSet")}</strong><small>{formatDate(`${currentWeek.date}T00:00:00`)}</small></div><span className={styles.weekFileCount}><MIcon name="attach_file" size={15} />{t("ClassWorkspacePage.fileCountUnit", { count: currentWeek.files.length })}</span></div> : <EmptyState icon="event" title={t("ClassWorkspacePage.noWeeksTitle")} action={<button type="button" className={styles.btnSecondary} onClick={() => onNavigate("weekly")}><MIcon name="calendar_view_week" size={16} />{t("ClassWorkspacePage.tabWeeklyLabel")}</button>} />}
      </section>
      <div className={styles.stack}>
        <section className={styles.overviewInfoCard} data-guide="class-overview-machines">
          <button type="button" className={styles.summaryRow} onClick={() => onNavigate("machines")}>
            <span><MIcon name="dns" size={17} />{machineSummary(item, t)}</span>
            <em>{t("ClassWorkspacePage.tabMachinesLabel")}<MIcon name="arrow_forward" size={15} /></em>
          </button>
        </section>
        <details className={`${styles.overviewInfoCard} ${styles.classInfoFold}`} data-guide="class-overview-info">
          <summary>
            <b>{t("ClassWorkspacePage.classInfoTitle")}</b>
            <span>{formatDate(`${item.startDate}T00:00:00`)}–{formatDate(`${item.endDate}T00:00:00`)} · {t("ClassWorkspacePage.bootLeadShort", { minutes: item.bootLeadMinutes })}</span>
            <MIcon name="expand_more" size={19} />
          </summary>
          <div className={styles.classFacts}>
            {/* 學期、地點、固定課表都在頁首，這裡只列頁首沒有的 */}
            <div><span>{t("ClassWorkspacePage.coursePeriodLabel")}</span><strong>{formatDate(`${item.startDate}T00:00:00`)}–{formatDate(`${item.endDate}T00:00:00`)}</strong></div>
            <div><span>{t("ClassWorkspacePage.bootLeadFieldLabel")}</span><strong>{t("ClassWorkspacePage.minutesSuffix", { minutes: item.bootLeadMinutes })}</strong></div><div><span>{t("ClassWorkspacePage.shutdownGraceFieldLabel")}</span><strong>{t("ClassWorkspacePage.minutesSuffix", { minutes: item.shutdownGraceMinutes })}</strong></div>
          </div>
        </details>
      </div>
    </div>
  </div>;
}

/* 批量移除的確認框裡最多列出幾位的名字，其餘寫「等 N 位」 */
const BATCH_NAME_PREVIEW = 5;

export function Students({ item, isAdmin, onRefresh }) {
  const { t } = useTranslation("teaching");
  const confirm = useConfirm();
  const toast = useToast();
  const [emails, setEmails] = useState("");
  const [busy, setBusy] = useState(false);
  /* 正在重試哪位補加學生的機器（那一列的重試鈕先停用） */
  const [retryingId, setRetryingId] = useState(null);
  const [showAdd, setShowAdd] = useState(false);
  const addDialog = useDialogPresence(showAdd);
  const [showGroupImport, setShowGroupImport] = useState(false);
  const groupImportDialog = useDialogPresence(showGroupImport);
  const fileRef = useRef(null);
  const [emailsInvalid, setEmailsInvalid] = useState(false);
  const emailsInputRef = useRef(null);
  /* 上次加入時找不到帳號、平台也允許「先加入名單」的信箱（學生還沒註冊）；實際要加入的只算輸入框裡還留著的 */
  const [unregistered, setUnregistered] = useState([]);
  const inviteEmails = pendingInviteEmails(emails, unregistered);
  const locked = item.status !== "planning";
  /* 班級可以上課後名單仍鎖定（不能匯入、移除），但還能補加學生：只留一顆加入學生，
     加入後立刻替他建機。補加學生的建機進度與重試也只在這時顯示 */
  const lateJoinOpen = item.status === "active";
  /* 加入視窗的警示說明：輸入框用 aria-describedby 指過去，報讀時一起念 */
  const lateJoinNoteId = useId();
  const allowance = lateJoinAllowance(item, isAdmin);
  let lateJoinNote = "";
  if (lateJoinOpen) {
    if (allowance.remaining === null) lateJoinNote = t("ClassWorkspacePage.lateJoinNoteUnlimited");
    else if (allowance.canAdd) lateJoinNote = t("ClassWorkspacePage.lateJoinNote", { count: allowance.remaining });
    /* 上限設成 0：不是「用完了」，是這個班只有管理員能補加 */
    else if (item.lateJoin.limit === 0) lateJoinNote = t("ClassWorkspacePage.lateJoinAdminOnly");
    else lateJoinNote = t("ClassWorkspacePage.lateJoinLimitReached", { limit: item.lateJoin.limit });
  }
  const [query, setQuery] = useState("");
  const keyword = query.trim().toLowerCase();
  const visibleStudents = keyword
    ? item.students.filter((student) => [student.full_name, student.email]
      .some((value) => String(value ?? "").toLowerCase().includes(keyword)))
    : item.students;
  /* 批量移除：只有準備中的班級能移除學生；只勾得到搜尋後看得見的那幾位 */
  const selection = useRowSelection(locked ? [] : visibleStudents.map((student) => student.id));
  const selectedStudents = visibleStudents.filter((student) => selection.isSelected(student.id));
  const [batchProgress, setBatchProgress] = useState(null); // { done, total }

  async function removeSelected() {
    const targets = selectedStudents;
    if (!targets.length || batchProgress) return;
    const names = targets.map((student) => student.full_name || student.email);
    const rest = names.length - BATCH_NAME_PREVIEW;
    const ok = await confirm({
      title: t("ClassWorkspacePage.batchRemoveTitle", { count: targets.length }),
      message: `${t("ClassWorkspacePage.batchRemoveDesc")}\n${joinList(names.slice(0, BATCH_NAME_PREVIEW))}${rest > 0 ? ` ${t("ClassWorkspacePage.batchNamesMore", { count: rest })}` : ""}`,
      confirmText: t("ClassWorkspacePage.removeLabel"),
      danger: true,
    });
    if (!ok) return;
    setBatchProgress({ done: 0, total: targets.length });
    /* 一次一位：每次移除都回傳整個班級，依序做完最後一份就是最新的名單 */
    const res = await runBatch(targets, (student) => TeachingClassesService.removeStudent(item.id, student.id), {
      concurrency: 1,
      onProgress: ({ done, total }) => setBatchProgress({ done, total }),
    });
    const latest = [...res.results].reverse().find((result) => result.ok)?.value;
    if (latest) onRefresh(latest);
    if (res.failed === 0) {
      toast.success(t("ClassWorkspacePage.batchRemovedToast", { count: res.succeeded }));
    } else {
      toast.error(t("ClassWorkspacePage.batchRemoveFailedKeptToast", { succeeded: res.succeeded, failed: res.failed }));
    }
    selection.replace(res.results.filter((result) => !result.ok).map((result) => result.item.id));
    setBatchProgress(null);
  }

  async function add(event) {
    event.preventDefault();
    const values = parseStudentEmails(emails);
    if (!values.length) {
      setEmailsInvalid(true);
      focusInvalidField(emailsInputRef.current);
      return;
    }
    setBusy(true);
    try {
      const result = await TeachingClassesService.addStudents(item.id, values);
      /* 找不到帳號的信箱可以先加入名單時，視窗留著、只留下那幾個，讓老師看過再決定；其餘照舊關掉。
         可以上課的班級不先加入還沒註冊的信箱（學生註冊前就會拿到機器），查不到的只列在提示裡 */
      const invitable = lateJoinOpen ? [] : invitableEmails(result);
      setEmails(invitable.join("\n"));
      setUnregistered(invitable);
      setShowAdd(invitable.length > 0);
      const notices = [lateJoinOpen && result.added > 0
        ? t("ClassWorkspacePage.lateJoinAddedToast", { count: result.added })
        : t("ClassWorkspacePage.addedStudentsCount", { count: result.added })];
      if (result.not_found?.length) notices.push(t("ClassWorkspacePage.notFoundList", { list: joinList(result.not_found) }));
      if (result.invalid_role?.length) notices.push(t("ClassWorkspacePage.invalidRoleList", { list: joinList(result.invalid_role) }));
      /* 讀不出 Email 的值、停用或待審等不能用的帳號：說出原因，不默默略過 */
      notices.push(...rosterProblemNotices(result, t));
      toast.success(joinSentence(notices));
      await onRefresh(result.class);
    } catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.addStudentsFailed")); }
    finally { setBusy(false); }
  }
  /* 學生還沒註冊也要先建機：老師看過找不到的信箱、確認沒打錯，就先加入名單。
     後端替這些信箱留帳號，學生之後用同一個信箱註冊就接手機器 */
  async function inviteUnregistered() {
    const targets = inviteEmails;
    if (!targets.length) return;
    setBusy(true);
    try {
      const result = await TeachingClassesService.addStudents(item.id, targets, { inviteUnregistered: true });
      const left = emailsAfterInvite(emails, targets, result);
      setEmails(left.join("\n"));
      setUnregistered([]);
      const invalidEmail = result.invalid_email ?? [];
      /* 留帳號時剛好撞到別人已註冊、但不能用的帳號（停用、待審等） */
      const unavailable = rosterProblemNotices({ unavailable: result.unavailable }, t);
      /* 還有沒加進去的（不是有效的 Email、不能加入的帳號）就留著視窗讓老師修 */
      setShowAdd(left.length > 0);
      setEmailsInvalid(left.length > 0);
      if (invalidEmail.length || unavailable.length) {
        toast.warning(joinClauses([
          invalidEmail.length
            ? t("UnregisteredInvite.invalidEmailMsg", { count: result.added, list: joinList(invalidEmail) })
            : t("UnregisteredInvite.addedMsg", { count: result.added }),
          ...unavailable,
        ]));
      } else toast.success(t("UnregisteredInvite.addedMsg", { count: result.added }));
      onRefresh(result.class);
    } catch (error) { toast.error(error?.message ?? t("UnregisteredInvite.failed")); }
    finally { setBusy(false); }
  }
  async function importCsv() {
    const file = fileRef.current?.files?.[0];
    if (!file) return;
    setBusy(true);
    try {
      const result = await TeachingClassesService.importStudents(item.id, file);
      const notices = [t("ClassWorkspacePage.csvImportedCount", { count: result.added })];
      if (result.not_found?.length) notices.push(t("ClassWorkspacePage.accountsNotFoundCount", { count: result.not_found.length }));
      if (result.invalid_role?.length) notices.push(t("ClassWorkspacePage.accountsInvalidRoleCount", { count: result.invalid_role.length }));
      notices.push(...rosterProblemNotices(result, t));
      toast.success(joinSentence(notices));
      /* 檔案裡還沒有帳號的信箱：帶進加入學生的視窗，老師看過可以先加入名單（原本打到一半的保留） */
      const invitable = invitableEmails(result);
      if (invitable.length) {
        setEmails((current) => [...new Set([...parseStudentEmails(current), ...invitable])].join("\n"));
        setUnregistered((current) => [...new Set([...current, ...invitable])]);
        setShowAdd(true);
      }
      onRefresh(result.class);
    } catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.csvImportFailed")); }
    finally { if (fileRef.current) fileRef.current.value = ""; setBusy(false); }
  }
  async function importGroup(group) {
    setBusy(true);
    try {
      const result = await TeachingClassesService.importGroup(item.id, group.id);
      setShowGroupImport(false);
      const notices = [t("ClassWorkspacePage.groupImportedCount", { name: group.name, count: result.added })];
      if (result.invalid_role?.length) notices.push(t("ClassWorkspacePage.groupSkippedNonStudents", { list: joinList(result.invalid_role) }));
      notices.push(...rosterProblemNotices(result, t));
      toast.success(joinSentence(notices));
      onRefresh(result.class);
    } catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.groupImportFailed")); }
    finally { setBusy(false); }
  }
  async function remove(studentId) {
    const ok = await confirm({
      title: t("ClassWorkspacePage.removeStudentConfirmTitle"),
      message: t("ClassWorkspacePage.removeStudentConfirmMessage"),
      confirmText: t("ClassWorkspacePage.removeLabel"),
      danger: true,
    });
    if (!ok) return;
    try { onRefresh(await TeachingClassesService.removeStudent(item.id, studentId)); }
    catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.removeFailed")); }
  }
  /* 補加學生的機器建失敗或網路設定失敗：只重送他這一位（後端判斷要重送哪幾台），回來的整個班級寫回快取 */
  async function retryMachines(studentId) {
    setRetryingId(studentId);
    try {
      await onRefresh(await TeachingClassesService.retryStudentMachines(item.id, studentId));
      toast.success(t("ClassWorkspacePage.lateJoinRetryStarted"));
    } catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.lateJoinRetryFailed")); }
    finally { setRetryingId(null); }
  }
  return <div className={styles.stack}>
    {/* 一列放完：標題與人數／機器數｜搜尋｜匯入與加入。勾選學生後整列原地換成批量移除（DataToolbar 會黏在頂端，
        所以它要直接放在 .stack 底下，包進別的容器就黏不住）。
        送出建機後名單鎖定：不擺三顆停用鈕，直接說明為什麼不能改；可以上課後說明還能補加幾位，旁邊一顆加入學生 */}
    <DataToolbar
      selecting={selectedStudents.length > 0}
      batch={(
        <BatchBar
          countLabel={t("ClassWorkspacePage.selectedCount", { count: selectedStudents.length })}
          onClear={selection.clear}
          progress={batchProgress && {
            text: t("ClassWorkspacePage.batchRemoving", batchProgress),
            done: batchProgress.done,
            total: batchProgress.total,
          }}
        >
          <BatchAction icon="person_remove" label={t("ClassWorkspacePage.removeLabel")} danger onClick={removeSelected} />
        </BatchBar>
      )}
    >
      <div className={styles.memberTitle}>
        <h2>{t("ClassWorkspacePage.studentsTitle")}</h2>
        {/* 機器數含老師自己那一套：名單鎖定後沒有下面那個勾選可以對照，在這裡註明，人數乘每人台數才對得上 */}
        <span>{t("ClassWorkspacePage.peopleCountUnit", { count: item.students.length })} · {t("ClassWorkspacePage.machinesReadyShort", { ready: item.readyMachines, total: item.totalMachines || 0 })}{locked && item.instructorMachine ? ` · ${t("ClassWorkspacePage.instructorSetIncluded")}` : ""}</span>
      </div>
      {item.students.length > 0 && <ToolbarSearch value={query} onChange={setQuery} placeholder={t("ClassWorkspacePage.searchStudentsPlaceholder")} />}
      {locked && lateJoinOpen && <div className={styles.memberLateJoinActions} data-guide="class-students-actions">
        <span className={styles.memberLockedNote}><MIcon name="lock" size={15} />{lateJoinNote}</span>
        {/* 補加到上限時停用，原因就是左邊那行 */}
        <button type="button" className={styles.btnSecondary} disabled={busy || !allowance.canAdd} onClick={() => setShowAdd(true)}><MIcon name="person_add" size={16} />{t("ClassWorkspacePage.addStudentsBtn")}</button>
      </div>}
      {locked && !lateJoinOpen && <span className={styles.memberLockedNote}><MIcon name="lock" size={15} />{t("ClassWorkspacePage.rosterLockedNote")}</span>}
      {!locked && <div className={styles.memberActions} data-guide="class-students-actions">
        <input ref={fileRef} className={styles.hiddenFileInput} type="file" accept=".csv,text/csv" onChange={importCsv} />
        <button type="button" className={styles.btnSecondary} disabled={busy} onClick={() => fileRef.current?.click()}><MIcon name="upload" size={16} />{t("ClassWorkspacePage.importCsvBtn")}</button>
        <button type="button" className={styles.btnSecondary} disabled={busy} onClick={() => setShowGroupImport(true)}><MIcon name="groups" size={16} />{t("ClassWorkspacePage.importGroupBtn")}</button>
        {/* 還沒有學生時，下方空狀態的「新增學生」就是入口，這裡不再放一顆 */}
        {item.students.length > 0 && <button type="button" className={styles.btnSecondary} disabled={busy} onClick={() => setShowAdd(true)}><MIcon name="person_add" size={16} />{t("ClassWorkspacePage.addStudentsBtn")}</button>}
      </div>}
    </DataToolbar>

    {/* 老師自己那一套機器：建立班級時預設就有，名單還能改的時候可以取消或補上；鎖定後不擺停用的勾選 */}
    {!locked && <InstructorMachineToggle className={styles.instructorPanel} classId={item.id} enabled={Boolean(item.instructorMachine)} disabled={busy || Boolean(batchProgress)} onChanged={onRefresh} />}

    <section className={styles.memberPanel} data-guide="class-students-list">
      {item.students.length && !visibleStudents.length ? <EmptyState icon="search_off" title={t("ClassWorkspacePage.emptySearchTitle")} action={<button type="button" className={styles.btnSecondary} onClick={() => setQuery("")}><MIcon name="search_off" size={16} />{t("EmptyState.clearSearch", { ns: "common" })}</button>} /> : item.students.length ? <div className={`${styles.memberList} ${locked ? styles.memberLocked : styles.memberSelectable}`}>
        {/* 欄位標題：和下方每列用同一組欄寬，VMID、日期這些數字才看得出是什麼 */}
        <div className={styles.memberColumns}>
          {!locked && <SelectCheckbox
            checked={selection.allSelected}
            indeterminate={selection.someSelected}
            onToggle={selection.toggleAll}
            ariaLabel={t("DataToolbar.selectAll", { ns: "common" })}
          />}
          <span>{t("ClassWorkspacePage.memberColStudent")}</span>
          <span>{t("ClassWorkspacePage.memberColVmid")}</span>
          <span>{t("ClassWorkspacePage.memberColMachines")}</span>
          <span>{t("ClassWorkspacePage.memberColJoined")}</span>
          {!locked && <span />}
        </div>
        {visibleStudents.map((student) => {
        const ready = student.machines.filter((machine) => machine.status === "completed").length;
        const checked = selection.isSelected(student.id);
        /* 補加的學生：姓名旁一律標出來；建機進度與重試只在可以上課時顯示。封存、回收之後機器是
           reclaimed，lateJoinRowState 會說「建立失敗」，那時機器欄照一般學生顯示 */
        const lateState = lateJoinRowState(student, item.nodes.length);
        const lateProgress = lateJoinOpen ? lateState : null;
        const retryable = lateProgress === "machineFailed" || lateProgress === "networkFailed";
        /* 勾選狀態下點整列也是勾選（移除鈕照舊） */
        return <article className={`${styles.memberRow} ${checked ? styles.memberRowSelected : ""} ${selection.selecting ? styles.memberRowSelectMode : ""}`} key={student.id} onClick={(event) => selection.rowClick(student.id, event)}>
          {!locked && <SelectCheckbox
            checked={checked}
            onToggle={(shiftKey) => selection.toggle(student.id, shiftKey)}
            ariaLabel={t("ClassWorkspacePage.selectStudentAria", { name: student.full_name || student.email })}
          />}
          {/* 還沒註冊的學生（老師先加入名單的）：姓名旁標出來，機器照樣會建 */}
          <div className={styles.memberIdentity}>{student.registered === false || lateState
            ? <div className={styles.memberNameLine}><strong>{student.full_name || student.email}</strong>{student.registered === false && <UnregisteredBadge />}{lateState && <em className={styles.lateJoinBadge}>{t("ClassWorkspacePage.lateJoinBadge")}</em>}</div>
            : <strong>{student.full_name || student.email}</strong>}<span>{student.email}</span></div>
          <span>{student.machines.length ? joinList(student.machines.map((machine) => machine.vmid ?? "—")) : "—"}</span>
          {/* 機器欄要留在第二個 span：窄版名單的欄位規則（.memberRow>span:nth-of-type）靠順序認欄 */}
          {retryable
            ? <span className={styles.memberRetryCell}>
              <em className={styles.memberFailedBadge}>{lateProgress === "machineFailed" ? t("ClassWorkspacePage.lateJoinMachineFailed", { ready, total: item.nodes.length }) : t("ClassWorkspacePage.lateJoinNetworkFailed")}</em>
              <button type="button" className={styles.memberRetry} disabled={retryingId === student.id} onClick={() => retryMachines(student.id)}><MIcon name="refresh" size={14} />{t("ClassWorkspacePage.lateJoinRetryBtn")}</button>
            </span>
            : lateProgress === "building" || lateProgress === "networkPending"
              /* 機器都建好了、網路還沒套完：還在進行中，不是就緒（之後可能還會失敗） */
              ? <span className={`${styles.memberMachineState} ${styles.memberBuilding}`}>{lateProgress === "building" ? t("ClassWorkspacePage.lateJoinBuilding", { ready, total: item.nodes.length }) : t("ClassWorkspacePage.lateJoinNetworkPending")}</span>
              : <span className={`${styles.memberMachineState} ${ready === item.nodes.length && item.nodes.length ? styles.memberReady : ""}`}>{item.nodes.length ? t("ClassWorkspacePage.readyCountLabel", { ready, total: item.nodes.length }) : t("ClassWorkspacePage.notBuiltLabel")}</span>}
          <span>{formatDate(student.joined_at)}</span>
          {/* 鎖定時連空欄都不留（.memberLocked 的欄寬少最後一欄） */}
          {!locked && <button type="button" className={styles.memberRemove} data-guide="class-students-remove" aria-label={t("ClassWorkspacePage.removeStudentAriaLabel")} onClick={() => remove(student.id)}><MIcon name="person_remove" size={17} /></button>}
        </article>;
      })}</div> : <EmptyState icon="group_add" title={t("ClassWorkspacePage.emptyStudentsTitle")} action={!locked && <button type="button" className={styles.btnPrimary} disabled={busy} onClick={() => setShowAdd(true)}><MIcon name="person_add" size={16} />{t("ClassWorkspacePage.addStudentsBtn")}</button>} />}
    </section>

    {addDialog.open && <Modal bare size="md" className={`${styles.createDialog} ${styles.studentDialog}`} closing={addDialog.closing} onClose={() => setShowAdd(false)} busy={busy} aria-labelledby="add-student-title"><header className={styles.createDialogHeader}><h2 id="add-student-title">{t("ClassWorkspacePage.addStudentsBtn")}</h2><button type="button" className={styles.iconBtn} aria-label={t("ClassWorkspacePage.closeAriaLabel")} disabled={busy} onClick={() => setShowAdd(false)}><MIcon name="close" size={19} /></button></header><form onSubmit={add}><div className={styles.studentDialogBody}>
      {/* 可以上課的班級：加入就立刻建機、不經審核、不能移除，送出前先講清楚 */}
      {lateJoinOpen && <p id={lateJoinNoteId} className={styles.dialogWarnNotice}><MIcon name="warning" size={16} /><span>{t("ClassWorkspacePage.lateJoinDialogNote")}</span></p>}
      <label className={styles.field}><span>{t("ClassWorkspacePage.emailFieldLabel")}</span><textarea ref={emailsInputRef} className={emailsInvalid ? styles.fieldInvalid : undefined} aria-describedby={lateJoinOpen ? lateJoinNoteId : undefined} rows={6} value={emails} onChange={(event) => { setEmails(event.target.value); setEmailsInvalid(false); }} placeholder="student01@example.edu&#10;student02@example.edu" autoFocus /></label>
      {/* 先加入還沒註冊的信箱只在準備中的班級提供 */}
      {!lateJoinOpen && <UnregisteredInvite className={styles.studentDialogInvite} emails={inviteEmails} busy={busy} onInvite={inviteUnregistered} />}
    </div><footer className={styles.createDialogFooter}><button type="button" className={styles.btnSecondary} disabled={busy} onClick={() => setShowAdd(false)}>{t("ClassWorkspacePage.cancelBtn")}</button><button type="submit" className={styles.btnPrimary} disabled={busy}>{busy ? t("ClassWorkspacePage.addingLabel") : t(lateJoinOpen ? "ClassWorkspacePage.lateJoinSubmitBtn" : "ClassWorkspacePage.addStudentsBtn")}</button></footer></form></Modal>}
    {groupImportDialog.open && <GroupImportDialog closing={groupImportDialog.closing} busy={busy} onClose={() => setShowGroupImport(false)} onImport={importGroup} />}
  </div>;
}

export function WeeklyContent({ item, onRefresh }) {
  const { t } = useTranslation("teaching");
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const [weeks, setWeeks] = useState(item.weeks);
  /* 這個班級還沒做完的上傳、刪除與儲存（依序一次一個）。不放元件狀態：切分頁會卸載這裡，
     切回來時還在傳的檔案要看得到、也要擋住儲存，否則送出的清單會漏掉它 */
  const pendingWrites = useWeeklyWrites(item.id);
  const saving = pendingWrites.includes(WEEKLY_SAVE);
  /* 還沒填主題就按「發布」的那週：主題欄亮紅框，開始打字就解除 */
  const [titleMissingWeek, setTitleMissingWeek] = useState("");
  const titleInputRefs = useRef({});
  /* 每週內容不跟著班級的時間鎖：封存（含到期自動封存）的班級一樣可以補主題、補教材、改發布，
     學生端照樣看得到。封存鎖住的是課表、名單與機器，不是這一頁 */
  /* 有還沒儲存的修改時，重抓回來的班級資料（審核／建機中每 3 秒一次）只更新檔案等
     伺服器欄位，不蓋掉老師正在打的主題、機器與發布狀態；按儲存成功後才整份換回伺服器版本 */
  const unsavedRef = useRef(false);
  const [hasUnsaved, setHasUnsaved] = useState(false);
  /* 每次手改都加一：儲存回來時拿來比對送出當下的版本，儲存途中又改過就不清未存狀態 */
  const editVersionRef = useRef(0);
  /* 未存修改註冊到跳離守衛：切分頁、側欄與重新整理都會先確認。單獨渲染時沒有
     Provider 就略過（與 FeedbackCard 相同做法） */
  const unsavedChanges = useUnsavedChangesOptional();
  const setDirty = unsavedChanges?.setDirty;
  useEffect(() => {
    if (!setDirty) return undefined;
    setDirty(hasUnsaved);
    return () => setDirty(false);
  }, [hasUnsaved, setDirty]);
  useEffect(() => {
    setWeeks((current) => (unsavedRef.current ? mergeUnsavedWeekEdits(item.weeks, current) : item.weeks));
  }, [item.weeks]);
  function update(id, key, value) {
    editVersionRef.current += 1;
    unsavedRef.current = true;
    setHasUnsaved(true);
    setWeeks((rows) => rows.map((row) => row.id === id ? { ...row, [key]: value } : row));
  }
  /* 沒填主題就按「發布」：不反灰擋掉（使用者會以為壞了），改成告訴他缺什麼——
     主題欄亮紅框、游標跳進去，並跳提示 */
  function setWeekStatus(week, published, value) {
    if ((value === "published") === published) return;
    if (value === "published" && !week.title.trim()) {
      setTitleMissingWeek(week.id);
      focusInvalidField(titleInputRefs.current[week.id]);
      toast.info(t("ClassWorkspacePage.publishNeedsTopicHint"));
      return;
    }
    update(week.id, "status", value);
  }
  /* 上傳、刪除教材回來的整個班級：併進畫面，也寫進班級快取。只改畫面的話，切到別的分頁再回來
     （這裡卸載再掛載）會從快取拿到寫入前的教材清單，接著按儲存，後端就把剛上傳的檔案移進回收桶。
     還沒儲存的主題與發布狀態不受影響（unsavedRef） */
  async function applyFileChange(result) {
    setWeeks((current) => mergeUnsavedWeekEdits(normalizeClass(result).weeks, current));
    await onRefresh(result);
  }
  async function upload(weekId, fileList) {
    const files = Array.from(fileList ?? []);
    if (!files.length) return;
    /* 每傳完一個就併進畫面與快取：後面的檔案失敗時，前面已存到伺服器的檔案仍要出現在清單上，
       否則接著按「儲存每週內容」送出的檔案清單會漏掉它，後端就把它刪了 */
    const { failed, lastError } = await runWeeklyWrite(item.id, weekId, () => uploadSequentially(files, async (file) => {
      await applyFileChange(await TeachingClassesService.uploadWeekFile(item.id, weekId, file));
    }));
    const done = files.length - failed.length;
    if (!failed.length) toast.success(t("ClassWorkspacePage.uploadedFilesCount", { count: done }));
    else if (files.length === 1) toast.error(lastError?.message ?? t("Error.generic", { ns: "common" }));
    else toast.error(t("CourseTemplateEditorPage.filesUploadPartialFail", { files: joinList(failed) }));
  }
  async function removeFile(weekId, file) {
    if (!file.id) return;
    try {
      await runWeeklyWrite(item.id, weekId, async () => {
        await applyFileChange(await TeachingClassesService.deleteWeekFile(item.id, weekId, file.id));
      });
      /* 沒有確認框：檔案移到資源回收桶，提示上可以直接復原（復原後重抓班級，檔案回到這一週） */
      trashedToast({ items: [{ kind: "class_week_file", id: file.id }], name: file.filename });
    }
    catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.removeFileFailed")); }
  }
  async function save() {
    /* 已發布的週次主題被清空後仍停在發布：送出前擋下，做法跟切到發布時一樣 */
    const missingTopicWeek = weeks.find((week) => isWeekVisible(week) && !week.title.trim());
    if (missingTopicWeek) {
      setTitleMissingWeek(missingTopicWeek.id);
      focusInvalidField(titleInputRefs.current[missingTopicWeek.id]);
      toast.info(t("ClassWorkspacePage.publishNeedsTopicHint"));
      return;
    }
    const versionAtSave = editVersionRef.current;
    // 教材只送已上傳檔案的 id：storage_key 由後端自己查，不再由前端帶
    // 第幾週、哪個時段、哪一天由課表決定，這裡改不了；只用課次的 id 指定是哪一列。
    // 這頁沒有選目標機器的欄位，原本設的照樣送回（不送會被清成「全部機器」）
    const payload = weeks.map((week) => ({ id: week.id, title: week.title.trim(), target_node_key: week.target_node_key ?? null, status: week.status, files: weekFilesPayload(week.files) }));
    try {
      await runWeeklyWrite(item.id, WEEKLY_SAVE, async () => {
        const result = await TeachingClassesService.replaceWeeks(item.id, payload);
        /* 儲存途中又改過時，未存狀態保留：onRefresh 寫回快取後，effect 會把
           這批新修改疊回伺服器版本，不會被送出時的版本蓋掉 */
        if (editVersionRef.current === versionAtSave) {
          unsavedRef.current = false;
          setHasUnsaved(false);
        }
        await onRefresh(result);
      });
      toast.success(t("ClassWorkspacePage.weeklySavedMsg"));
    } catch (error) { toast.error(error?.message ?? t("ClassWorkspacePage.saveFailed")); }
  }
  /* 一週一次的班級每列就是一週；一週好幾次時一列是一次上課，數量要說「次」 */
  const inWeeks = countedInWeeks(weeks);
  return <div className={styles.stack}>
    <section className={styles.card} data-guide="class-weekly-list">
      <div className={styles.cardHeader}><div><h2>{t(inWeeks ? "ClassWorkspacePage.weeklyContentHeader" : "ClassWorkspacePage.weeklyContentHeaderSessions", { count: weeks.length })}</h2><p>{t("ClassWorkspacePage.weeklyPublishHint")}</p></div><span className={styles.weekVisibleCount}>{t(inWeeks ? "ClassWorkspacePage.weeksVisibleCount" : "ClassWorkspacePage.sessionsVisibleCount", { count: visibleWeekCount(weeks) })}</span></div>
      <div className={styles.weekRows}>
        <div className={styles.weekRowsHead}><span>{t("ClassWorkspacePage.weekColWeek")}</span><span>{t("ClassWorkspacePage.topicTaskLabel")}</span><span>{t("ClassWorkspacePage.taskFilesLabel")}</span><span>{t("ClassWorkspacePage.weekColVisible")}</span></div>
        {weeks.map((week) => {
          const published = isWeekVisible(week);
          return <article key={week.id} data-guide="class-weekly-row">
            <div className={styles.weekDate}><strong>{meetingLabel(week)}</strong><span>{week.date}</span></div>
            <input
              ref={(node) => { titleInputRefs.current[week.id] = node; }}
              className={`${styles.weekTitleInput} ${titleMissingWeek === week.id ? styles.fieldInvalid : ""}`}
              aria-invalid={titleMissingWeek === week.id}
              maxLength={255}
              value={week.title}
              onChange={(event) => {
                update(week.id, "title", event.target.value);
                if (titleMissingWeek === week.id) setTitleMissingWeek("");
              }}
              placeholder={t("ClassWorkspacePage.topicPlaceholder")}
            />
            <div className={styles.weekFileList} data-guide="class-weekly-files">
              {week.files.map((file) => <span className={styles.weekFileChip} key={file.id ?? file.filename}><MIcon name="description" size={15} /><b>{file.filename}</b>{file.id && <button type="button" disabled={pendingWrites.includes(week.id)} aria-label={t("ClassWorkspacePage.removeFileAria", { filename: file.filename })} onClick={() => removeFile(week.id, file)}><MIcon name="close" size={14} /></button>}</span>)}
              <FileDropzone compact multiple title={t("common:FileDropzone.titleShort")} uploading={pendingWrites.includes(week.id)} onFiles={(files) => upload(week.id, files)} />
            </div>
            {/* 草稿｜發布 二選一：兩個選項都看得到，這週目前是哪個就亮哪個。
                沒填主題時「發布」看起來淡一點但點得下去，點了由 setWeekStatus 說明缺什麼 */}
            <div className={styles.weekVisible} data-guide="class-weekly-visibility">
              <SegmentedControl
                className={styles.weekStatusControl}
                ariaLabel={t("ClassWorkspacePage.weekVisibleAria", { label: meetingLabel(week) })}
                value={published ? "published" : "draft"}
                onChange={(value) => setWeekStatus(week, published, value)}
                options={[
                  { value: "draft", label: t("ClassWorkspacePage.weekStatusDraft") },
                  {
                    value: "published",
                    label: t("ClassWorkspacePage.weekStatusPublished"),
                    buttonProps: { "aria-disabled": !published && !week.title.trim() ? "true" : undefined },
                  },
                ]}
              />
            </div>
          </article>;
        })}
      </div>
      <div className={styles.actionFooter} data-guide="class-weekly-save"><button type="button" className={styles.btnPrimary} disabled={pendingWrites.length > 0} onClick={save}><MIcon name="save" size={16} />{saving ? t("ClassWorkspacePage.savingLabel") : t("ClassWorkspacePage.saveWeeklyBtn")}</button></div>
    </section>
  </div>;
}

/* 唯讀拓撲節點：外觀與防火牆拓撲、課程環境編輯器同一套 .vmNode，差別只在
   不能拖曳連線。角色與對外服務是課程環境宣告的內容，這裡一併顯示。 */
function ReadonlyMachineNode({ data }) {
  const { t } = useTranslation("teaching");
  const { node, publicationCount } = data;
  const spec = `${node.cpu} CPU · ${Math.round(node.memory_mb / 1024)} GB · ${node.disk_gb} GB`;
  return <div className={`${fwStyles.vmNode} ${styles.courseMachineNode} ${styles.flowMachineNodeStatic}`}>
    <NodeHandles />
    <div className={fwStyles.vmStatus} style={{ background: "var(--color-status-neutral)" }} />
    <div className={fwStyles.vmInfo}>
      <span className={fwStyles.vmName} title={node.name}>{node.name}</span>
      {/* 副標只寫規格，跟教學環境編輯器一致；角色與完整規格放滑過提示 */}
      <span className={`${fwStyles.vmMeta} ${styles.courseMachineMeta}`} title={node.role ? `${node.role} · ${spec}` : spec}>{spec}</span>
    </div>
    <MIcon name={node.resource_type === "lxc" ? "terminal" : "dns"} size={15} />
    {publicationCount > 0 && <span className={fwStyles.exposedBadge} title={t("ClassWorkspacePage.nodePublicCount", { count: publicationCount })}>
      <MIcon name="public" size={11} />{publicationCount}
    </span>}
  </div>;
}

const READONLY_NODE_TYPES = { classMachine: ReadonlyMachineNode, gateway: GatewayNode };
const READONLY_EDGE_TYPES = { connection: ConnectionEdge };

/* 對外服務清單：與課程環境編輯器側欄的摘要同一套說法。網址是每位學生各一個，
   模板只存網址前綴（開課時後面才接亂碼），所以這裡顯示的是前綴而不是實際網址。 */
function PublicationSummary({ item }) {
  const { t } = useTranslation("teaching");
  const nameByKey = useMemo(
    () => Object.fromEntries(item.nodes.map((node) => [node.node_key, node.name])),
    [item.nodes],
  );
  return <div className={styles.classPublicationList} data-guide="class-machines-publications">
    {item.publications.map((publication) => <div key={publication.id} className={styles.classPublicationRow}>
      <span className={styles.classPublicationIcon}>
        <MIcon name={publication.mode === "domain" ? "public" : "swap_horiz"} size={16} />
      </span>
      <div>
        <strong>{nameByKey[publication.node_key] ?? publication.node_key} · Port {publication.port}</strong>
        <small>{publication.mode === "domain"
          ? t("ClassWorkspacePage.publicationDomainHint", { hostname: `${publication.hostname_prefix ?? ""}` })
          : t("ClassWorkspacePage.publicationForwardHint")}</small>
      </div>
    </div>)}
  </div>;
}

function TopologyPreview({ item }) {
  const { t } = useTranslation("teaching");
  /* 畫布配色跟防火牆頁一樣跟著主題；沒有 provider 就當淺色 */
  const theme = useContext(ThemeContext)?.theme ?? "light";
  const [showInternet, setShowInternet] = useState(false);
  const [selectedKey, setSelectedKey] = useState("");
  const publications = useMemo(
    () => (item.publications ?? []).map((publication, index) => normalizePublication(publication, index)),
    [item.publications],
  );
  const publicationCounts = useMemo(() => {
    const counts = {};
    for (const publication of publications) counts[publication.nodeKey] = (counts[publication.nodeKey] ?? 0) + 1;
    return counts;
  }, [publications]);
  const nameOf = (key) => (key === null || key === undefined || key === INTERNET_KEY
    ? t("GatewayNode.internet", { ns: "network" })
    : (item.nodes.find((node) => String(node.node_key) === String(key))?.name ?? String(key)));

  /* 這張圖不能改，但節點可以拖開來看（只影響畫面，不改課程環境存的座標）；
     節點交給 ReactFlow 維護，資料更新時拖過的沿用畫布上的當下位置 */
  const [nodes, setNodes, onNodesChange] = useNodesState([]);
  const initialNodes = useMemo(() => {
    const machines = item.nodes.map((node, index) => {
      // 老師在課程環境排好的座標優先；環境版本查不到才退回依序排開
      const saved = item.nodePositions?.[node.node_key];
      return {
        id: String(node.node_key),
        type: "classMachine",
        position: saved
          ? { x: Number(saved.x), y: Number(saved.y) }
          : { x: 70 + index * 250, y: 95 + (index % 2) * 35 },
        data: { node, publicationCount: publicationCounts[node.node_key] ?? 0 },
      };
    });
    /* 起始位置：機器靠太近、連線標籤會被隔壁那台蓋住時，顯示時把它們推開
       （只影響這裡畫出來的位置，不改課程環境存的座標；已發布的教學環境編輯器同一套） */
    const { positions, internet } = frozenTopologyLayout(machines);
    const placed = machines.map((node) => ({ ...node, position: positions.get(node.id) }));
    return [...placed, { id: INTERNET_KEY, type: "gateway", position: internet, data: {} }];
  }, [item.nodes, item.nodePositions, publicationCounts]);
  useEffect(() => {
    setNodes((previous) => {
      const dragged = new Map(previous.map((node) => [node.id, node.position]));
      return initialNodes.map((node) => ({ ...node, position: dragged.get(node.id) ?? node.position }));
    });
  }, [initialNodes, setNodes]);
  /* 放得離別台太近就推開到最近的空處（跟防火牆頁同一套） */
  const settleNodes = useCallback((_event, _node, droppedNodes) => {
    setNodes((previous) => applyMoves(previous, settleDraggedNodes(previous, droppedNodes).moves));
  }, [setNodes]);

  const edges = useMemo(() => {
    const peers = item.topologyEdges.map((edge, index) => {
      const id = `peer-${edge.id ?? index}`;
      const bidirectional = edge.direction === "bidirectional";
      return {
        id,
        source: String(edge.source_node_key),
        target: String(edge.target_node_key),
        type: "connection",
        data: {
          edge: { source_vmid: String(edge.source_node_key), target_vmid: String(edge.target_node_key), direction: edge.direction, ports: [peerDetailPort(edge)] },
          label: peerEdgeLabel(bidirectional ? t("ClassWorkspacePage.directionBidirectional") : t("ClassWorkspacePage.directionOneWay"), edge),
          showLabel: true,
          selected: selectedKey === id,
          onSelect: () => setSelectedKey((current) => (current === id ? "" : id)),
        },
      };
    });
    const inbound = publications.map((publication) => {
      const id = `publication-${publication.id}`;
      return {
        id,
        source: INTERNET_KEY,
        target: String(publication.nodeKey),
        type: "connection",
        data: {
          edge: { source_vmid: null, target_vmid: String(publication.nodeKey), direction: "one_way", ports: [publicationDetailPort(publication)] },
          label: publicationLabel(t, publication),
          showLabel: true,
          selected: selectedKey === id,
          onSelect: () => setSelectedKey((current) => (current === id ? "" : id)),
        },
      };
    });
    /* 上網線是預設策略：每台都有，預設藏起來、要看再開（與防火牆頁相同） */
    const outbound = item.nodes.map((node) => {
      const id = `outbound-${node.node_key}`;
      return {
        id,
        source: String(node.node_key),
        target: INTERNET_KEY,
        type: "connection",
        hidden: !showInternet,
        data: {
          edge: { source_vmid: String(node.node_key), target_vmid: null, direction: "one_way", ports: [] },
          label: "",
          showLabel: true,
          selected: selectedKey === id,
          onSelect: () => setSelectedKey((current) => (current === id ? "" : id)),
        },
      };
    });
    return routeEdges([...peers, ...inbound, ...outbound], nodes);
  }, [item.topologyEdges, item.nodes, publications, nodes, selectedKey, showInternet, t]);

  const detail = useMemo(() => edges.find((edge) => edge.id === selectedKey)?.data.edge ?? null, [edges, selectedKey]);
  const detailPanel = useDialogPresence(detail, 220);
  function toggleInternet() {
    const next = !showInternet;
    setShowInternet(next);
    if (!next && selectedKey.startsWith("outbound-")) setSelectedKey("");
  }
  // 高度跟著節點數走，一台機器不該撐出一整片空網格。
  const canvasHeight = Math.min(520, 360 + Math.max(0, item.nodes.length - 1) * 80);
  /* .card 是 flex column：.flowWrap 的 flex:1（basis 0）+ min-height:0 會把畫布壓成 0 高，
     inline 的 flex:none 才壓得過兩個 class */
  return <div className={`${styles.readonlyTopology} ${fwStyles.flowWrap}`} style={{ height: canvasHeight, flex: "none" }} data-guide="class-machines-topology">
    <ReactFlow
      nodes={nodes}
      edges={edges}
      nodeTypes={READONLY_NODE_TYPES}
      edgeTypes={READONLY_EDGE_TYPES}
      onNodesChange={onNodesChange}
      onNodeDragStop={settleNodes}
      nodesDraggable
      nodesConnectable={false}
      elementsSelectable={false}
      onEdgeClick={(_, edge) => edge.data?.onSelect?.()}
      onPaneClick={() => setSelectedKey("")}
      deleteKeyCode={null}
      fitView
      /* 自動置中最多放大到 1 倍：機器少時才不會被放到 1.5 倍、字比編輯器大一圈；手動仍可拉近 */
      fitViewOptions={{ padding: "8.33%", maxZoom: 1 }}
      minZoom={0.5}
      maxZoom={1.5}
      forceColorMode={theme}
      proOptions={{ hideAttribution: true }}
    >
      <Background variant={BackgroundVariant.Dots} gap={20} size={1} />
      <Controls showInteractive={false} />
      <Panel position="top-left">
        <div className={fwStyles.toolbar}>
          <button type="button" className={`${fwStyles.toolbarBtn} ${showInternet ? fwStyles.toolbarBtnActive : ""}`} onClick={toggleInternet}>
            <MIcon name={showInternet ? "public" : "public_off"} size={16} />
            {t("FirewallPage.internetLines", { ns: "network" })}
          </button>
        </div>
      </Panel>
      <Panel position="bottom-left" style={{ marginLeft: 60 }}>
        <div className={fwStyles.legend}>
          <span className={fwStyles.legendItem}><i className={`${fwStyles.legendLine} ${fwStyles.legendInbound}`} />{t("FirewallPage.legendInbound", { ns: "network" })}</span>
          <span className={`${fwStyles.legendItem} ${showInternet ? "" : fwStyles.legendItemHidden}`}><i className={`${fwStyles.legendLine} ${fwStyles.legendOutbound}`} />{t("FirewallPage.legendOutbound", { ns: "network" })}</span>
          <span className={fwStyles.legendItem}><i className={`${fwStyles.legendLine} ${fwStyles.legendInternal}`} />{t("FirewallPage.legendInternal", { ns: "network" })}</span>
        </div>
      </Panel>
    </ReactFlow>
    {/* 只看不改：同一個細節面板，但沒有刪除鈕；原因寫在刪除鈕原本的位置 */}
    {detailPanel.item && <ConnectionDetailPanel
      edge={detailPanel.item}
      resolveName={nameOf}
      allowOpen={false}
      lockedHint={t("ConnectionPanel.lockedPublished", { ns: "network" })}
      closing={detailPanel.closing}
      onClose={() => setSelectedKey("")}
    />}
  </div>;
}

export function Machines({ item, templates, template, onRefresh, onTemplate, createdTemplateId, templatesLoading = false, templatesError = null, onRetryTemplates }) {
  const { t } = useTranslation("teaching");
  const navigate = useNavigate();
  const toast = useToast();
  const [choosing, setChoosing] = useState(false);
  /* state 要等重渲染才看得到，連點在同一個 tick 內仍會送出兩次；ref 同步寫入先擋住重複送出 */
  const choosingRef = useRef(false);
  const createdNoticeShown = useRef(false);
  useEffect(() => {
    if (!createdTemplateId || createdNoticeShown.current) return;
    createdNoticeShown.current = true;
    toast.info(t("ClassWorkspacePage.templateCreatedMsg"));
  }, [createdTemplateId, toast, t]);
  const locked = item.status !== "planning";
  async function choose(candidate) {
    if (choosingRef.current) return;
    const invalidNode = candidate.nodes.find((node) => !courseNodeHasUsableSource(node));
    if (invalidNode) {
      toast.error(t("ClassWorkspacePage.unboundSourceMsg", { name: invalidNode.name, sourceLabel: invalidNode.sourceType === "custom" ? t("ClassWorkspacePage.baseImageLabel") : t("ClassWorkspacePage.machineTemplateLabel") }));
      return;
    }
    choosingRef.current = true;
    setChoosing(true);
    try {
      const result = await TeachingClassesService.selectCourse(item.id, candidate.versionId);
      onTemplate(candidate.id); onRefresh(result);
    } catch (error) {
      toast.error(error?.message ?? t("ClassWorkspacePage.applyEnvFailed"));
    }
    /* 成功與失敗都要解除停用：放在 try/catch 之後，catch 裡不可提早 return */
    choosingRef.current = false;
    setChoosing(false);
  }
  // 鎖定後不該再擺一份選不了的清單：直接呈現已套用的環境與它的拓撲。
  if (locked) {
    /* 每位學生的規格合計 × 套數（老師自己那一套也算）= 開課要吃掉的配額 */
    const perStudentSpec = environmentSpecs(item.nodes);
    const classSpec = environmentSpecs(item.nodes, Math.max(1, machineSetCount(item)));
    return <div className={styles.stack}>
      <section className={styles.card} data-guide="class-machines-applied">
        <div className={styles.cardHeader}>
          <div><h2>{t("ClassWorkspacePage.appliedEnvTitle")}</h2><p>{item.course_environment ? `${item.course_environment.name} · v${item.course_environment.version}` : t("ClassWorkspacePage.appliedEnvFallback")}</p></div>
          <span className={styles.lockBadge}><MIcon name="lock" size={14} />{t("ClassWorkspacePage.settingsLockedLabel")}</span>
        </div>
        <div className={styles.envFacts}>
          <div><span>{t("ClassWorkspacePage.envFactPerStudent")}</span><strong>{t("ClassWorkspacePage.machineCountUnit", { count: item.nodes.length })}</strong></div>
          <div><span>{t("ClassWorkspacePage.envFactStudents")}</span><strong>{t("ClassWorkspacePage.peopleCountUnit", { count: item.students.length })}</strong></div>
          {/* 拓撲與對外服務在下面的畫布看得到，這裡只講開課會吃掉多少資源 */}
          <div><span>{t("ClassWorkspacePage.envFactPerStudentSpec")}</span><strong title={t("ClassWorkspacePage.envFactSpecValue", perStudentSpec)}>{t("ClassWorkspacePage.envFactSpecValue", perStudentSpec)}</strong></div>
          <div><span>{t("ClassWorkspacePage.envFactClassSpec")}</span><strong title={t("ClassWorkspacePage.envFactSpecValue", classSpec)}>{t("ClassWorkspacePage.envFactSpecValue", classSpec)}</strong></div>
        </div>
        {item.publications.length > 0 && <PublicationSummary item={item} />}
        {item.nodes.length > 0 && <TopologyPreview item={item} />}
      </section>
    </div>;
  }

  return <div className={styles.stack}>
    <section className={styles.card} data-guide="class-machines-choose">
      <div className={styles.cardHeader}><div><h2>{t("ClassWorkspacePage.chooseEnvTitle")}</h2><p>{t("ClassWorkspacePage.chooseEnvDesc")}</p></div><div className={styles.pageActions} data-guide="class-machines-create"><button type="button" className={styles.btnSecondary} onClick={() => navigate(`/course-template-management/new?returnTo=${encodeURIComponent(`/class-management/${item.id}/machines`)}`)}><MIcon name="add" size={16} />{t("ClassWorkspacePage.createNewEnvBtn")}</button></div></div>
      {templatesLoading ? <LoadingState text={t("ClassWorkspacePage.loadingPublishedEnvs")} /> : templatesError ? <EmptyState icon="error_outline" title={templatesError} action={onRetryTemplates ? <button type="button" className={styles.btnSecondary} onClick={() => onRetryTemplates()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button> : undefined} /> : <>
        <div className={styles.envChoices}>{templates.map((candidate) => <EnvironmentChoice key={candidate.versionId} candidate={candidate} selected={template?.id === candidate.id} suggested={String(candidate.id) === String(createdTemplateId)} disabled={choosing} onSelect={() => choose(candidate)} />)}</div>
        {!templates.length && <div className={styles.emptyState}><p>{t("ClassWorkspacePage.noPublishedEnvNote")}</p></div>}
      </>}
    </section>
    {item.nodes.length > 0 && <section className={styles.card}>
      <div className={styles.cardHeader}>
        <div><h2>{t("ClassWorkspacePage.topologyTitle")}</h2></div>
        <span className={styles.topologySummary}>{t("ClassWorkspacePage.perStudentUnit", { count: item.nodes.length })} · {item.topologyEdges.length ? t("ClassWorkspacePage.envFactLinkCount", { count: item.topologyEdges.length }) : t("ClassWorkspacePage.envFactNoLink")} · {item.publications.length ? t("ClassWorkspacePage.topologyPublicCount", { count: item.publications.length }) : t("ClassWorkspacePage.topologyNoPublic")}</span>
      </div>
      <TopologyPreview item={item} />
      {item.publications.length > 0 && <PublicationSummary item={item} />}
    </section>}
  </div>;
}

// 熱力圖：精簡卡片（座號 姓名＋數值＋細進度條）。使用中的依使用率上三階主題色，越忙越深；
// 高負載改淡紅；關機、暫無資料用虛線、點線框不上色。旁邊的「需要注意」清單再把該看的人列出來。
const HIGH_USAGE = 80;

function heatTone(state, usage) {
  if (state === "off") return "off";
  if (state !== "on" || usage === null) return "unknown";
  if (usage >= HIGH_USAGE) return "high";
  if (usage >= 60) return "busy";
  return usage >= 30 ? "mid" : "low";
}

const StudentHeatTile = memo(function StudentHeatTile({
  canWatch,
  email,
  index,
  machine,
  machineName,
  metricLabel,
  name,
  nodeName,
  nodeType,
  onWatch,
  state,
  student,
  usage,
  vmid,
  watching,
}) {
  const { t } = useTranslation("teaching");
  const seat = String(index + 1).padStart(2, "0");
  const tone = heatTone(state, usage);
  const detail = tone === "off" ? t("ClassWorkspacePage.offLabel") : tone === "unknown" ? t("ClassWorkspacePage.noDataLabel") : `${metricLabel} ${usage}%`;
  const machineLabel = vmid ? t("ClassWorkspacePage.vmFallbackName", { vmid }) : machineName || t("ClassWorkspacePage.notBuiltLabel");
  const clickable = canWatch && !watching;
  const value = tone === "off" ? t("ClassWorkspacePage.offLabel") : tone === "unknown" ? t("ClassWorkspacePage.noDataLabel") : `${usage}%`;
  // 不用 disabled：停用的按鈕在部分瀏覽器不顯示 title 提示，VM 編號等細節放在提示裡
  return <button
    type="button"
    className={`${styles.heatTile} ${styles[`heatTile_${tone}`] ?? ""} ${clickable ? styles.heatTileClickable : ""}`}
    title={`${seat} ${name}
${email ?? ""}
${nodeName} · ${machineLabel}
${detail}${canWatch ? `
${t("ClassWorkspacePage.clickToWatchLabel")}` : ""}`}
    aria-label={canWatch ? t("ClassWorkspacePage.openStudentMachineAria", { machine: nodeName, name: `${seat} ${name}` }) : `${seat} ${name}，${detail}`}
    aria-disabled={!clickable}
    onClick={() => { if (clickable) onWatch(student, machine, { name: nodeName, resource_type: nodeType }); }}
  >
    <span className={styles.heatTileHead}><span>{seat} {name}</span><b>{value}</b></span>
    {tone !== "off" && tone !== "unknown" && <span className={styles.heatBar}><i style={{ width: `${usage}%` }} /></span>}
  </button>;
});

/** 學生格上方的「需要注意」一條：高負載（由高到低）與上課中關機的學生，排成可點的小卡；
    沒有狀況時只有一行字，全班都關機時只說一句，不列整班。放在上方而不是右欄：右欄常常只有一兩筆，卻一直佔掉學生格的寬度 */
function HeatAttention({ cells, nodeName, nodeType, onWatch, watching }) {
  const { t } = useTranslation("teaching");
  const anyOn = cells.some((cell) => cell.state === "on");
  // 只有每一台都確定是關機才說「全部關機」；讀不到資料（還在載入、查詢失敗）不算
  const allOff = cells.length > 0 && cells.every((cell) => cell.state === "off");
  const high = cells.filter((cell) => heatTone(cell.state, cell.usage) === "high").sort((a, b) => b.usage - a.usage);
  const off = anyOn ? cells.filter((cell) => cell.state === "off") : [];
  const rows = [...high, ...off];
  return <section className={styles.heatAttention} data-guide="class-progress-attention" aria-label={t("ClassWorkspacePage.attentionTitle")}>
    <strong className={styles.heatAttentionTitle}>
      {t("ClassWorkspacePage.attentionTitle")}
      {rows.length > 0 && <span className={styles.heatAttentionCount}>{rows.length}</span>}
    </strong>
    {allOff
      ? <p>{t("ClassWorkspacePage.attentionAllOff")}</p>
      : rows.length === 0
        ? <p>{t("ClassWorkspacePage.attentionEmpty")}</p>
        : <ul className={styles.heatAttentionList}>{rows.map(({ student, machine, index, state, usage }) => {
          const seat = String(index + 1).padStart(2, "0");
          const name = student.full_name || student.email || t("ClassWorkspacePage.studentFallbackName", { index: index + 1 });
          const canWatch = Boolean(machine?.vmid) && state === "on" && !watching;
          const content = <><span>{seat}</span><strong>{name}</strong>{state === "off" ? <em>{t("ClassWorkspacePage.offLabel")}</em> : <b>{usage}%</b>}</>;
          return <li key={student.id}>{canWatch
            ? <button type="button" className={styles.heatAttentionChip} onClick={() => onWatch(student, machine, { name: nodeName, resource_type: nodeType })} aria-label={t("ClassWorkspacePage.openStudentMachineAria", { machine: nodeName, name })}>{content}</button>
            : <div className={styles.heatAttentionChip}>{content}</div>}</li>;
        })}</ul>}
  </section>;
}

export function StudentMachines({ item, currentUserId }) {
  const { t } = useTranslation("teaching");
  const toast = useToast();
  const [selectedNodeId, setSelectedNodeId] = useState(() => String(item.nodes[0]?.id ?? ""));
  const [metric, setMetric] = useState("cpu");
  /* 熱力圖用量：10 秒輪詢、分頁隱藏時暫停；最近一次沒抓到就亮「更新失敗」，畫面沿用上一份 */
  const usageQuery = useClassResourceUsageQuery(item.id, { refetchInterval: USAGE_POLL_MS, select: selectUsageByVmid });
  const usageByVmid = usageQuery.data ?? EMPTY_USAGE;
  /* 有資料時看最近一次重抓；還沒資料時 v5 每次重試都把 isError 清掉，改看 useLoadError，重試期間維持「更新失敗」 */
  const usageLoadError = useLoadError(usageQuery).error;
  const usageStatus = usageQuery.data !== undefined
    ? (usageQuery.isError ? "error" : "ready")
    : usageLoadError ? "error" : "loading";
  /* 可拿來廣播的機器；讀不到時顯示讀取失敗與重試，不把失敗當成沒有可直播的機器 */
  const sourcesQuery = useClassBroadcastSourcesQuery(item.id);
  const sources = sourcesQuery.data ?? EMPTY;
  const sourcesLoad = useLoadError(sourcesQuery);
  const sourcesFailed = Boolean(sourcesLoad.error) && !sources.length;
  const sourcesLoading = sourcesQuery.data === undefined && !sourcesLoad.error;
  const [watch, setWatch] = useState(null);
  const [terminal, setTerminal] = useState(null);
  const [watching, setWatching] = useState(false);
  const [broadcasting, setBroadcasting] = useState(false);
  const [broadcast, setBroadcast] = useState(null);
  const [power, setPower] = useState(null);
  const confirm = useConfirm();
  const classCache = useTeachingClassCacheUpdater();
  const classVmids = useMemo(
    () => [...item.students, ...(item.instructorMachine ? [item.instructorMachine] : [])]
      .flatMap((member) => member.machines.map((machine) => machine.vmid).filter(Boolean)),
    [item.students, item.instructorMachine],
  );

  const watchRef = useRef(null);
  const mountedRef = useRef(false);

  useEffect(() => {
    watchRef.current = watch;
  }, [watch]);

  /* 觀看（monitor）session 只屬於這個畫面的對話框：切到別的步驟、瀏覽器上一頁等直接卸載時
     不會經過 closeWatch，這裡補收掉，不要留一個佔住該 VM 的 session 在伺服器上。
     mountedRef 讓卸載後才建好的 session（createSession 還在路上就切走）也能在 openWatch 裡收掉。
     關閉分頁／重新整理不會觸發 React 卸載，另掛 pagehide 盡力收掉（送不出去時後端 30 秒閒置也會回收） */
  useEffect(() => {
    mountedRef.current = true;
    function stopCurrentWatch() {
      const current = watchRef.current;
      watchRef.current = null;
      if (current) ClassroomService.stopSession(current.sessionId).catch(() => {});
    }
    /* 頁面進 bfcache 再回來時 session 已結束，順手關掉對話框，不要留一個連不上的畫面 */
    function handlePageHide() {
      stopCurrentWatch();
      setWatch(null);
    }
    window.addEventListener("pagehide", handlePageHide);
    return () => {
      mountedRef.current = false;
      window.removeEventListener("pagehide", handlePageHide);
      stopCurrentWatch();
    };
  }, []);

  /* 廣播要跨頁面持續（老師切去別的步驟學生仍看得到），但重新整理或切回來時本地狀態已經沒了；
     從伺服器找回這個班級進行中的廣播，「停止廣播」按鈕才會再出現。
     每個班級只找回一次，而且要是新鮮的清單（快取過期就等這次重抓回來），
     之後的開始／停止都以本地狀態為準，晚到的舊清單不會把停掉的廣播帶回來 */
  const sessionsQuery = useClassroomSessionsQuery({ refetchInterval: false });
  /* 開始／停止廣播後把清單標成過期：不然 5 秒內切到別的分頁再切回來，會把廣播前的舊清單當成新鮮的，
     找不回進行中的廣播，「停止廣播」按鈕就不見了 */
  const classroomCache = useClassroomCacheUpdater();
  const sessionsFresh = sessionsQuery.data !== undefined && !sessionsQuery.isFetching
    && (sessionsQuery.isFetchedAfterMount || !sessionsQuery.isStale);
  const sessions = sessionsFresh ? sessionsQuery.data : null;
  const broadcastRestoredForRef = useRef(null);
  /* 廣播是從哪一次清單抓回來的基準：只有在廣播開始或找回之後、成功抓回更新的
     清單裡沒有這則廣播時，才能判定伺服器已結束它。重抓失敗時 TanStack 會留著
     舊清單（dataUpdatedAt 與陣列參考都不變），不能拿舊清單清掉正在進行的廣播 */
  const broadcastBaselineRef = useRef(null);
  useEffect(() => {
    if (!Array.isArray(sessions) || broadcastRestoredForRef.current === item.id) return;
    broadcastRestoredForRef.current = item.id;
    const live = sessions.find((session) => session.mode === "broadcast" && String(session.class_id) === String(item.id));
    if (live) {
      broadcastBaselineRef.current = { updatedAt: sessionsQuery.dataUpdatedAt, data: sessions };
      setBroadcast((current) => current ?? live);
    }
  }, [sessions, item.id]);

  /* sessions 是在廣播開始或找回之後成功抓回的更新清單、且本地記得的廣播已不在
     其中時，代表伺服器已結束它：清掉本地狀態，讓來源選單回來，不必靠重新整理
     才看得出廣播已結束 */
  useEffect(() => {
    if (!Array.isArray(sessions) || !broadcast) return;
    if (sessions.some((session) => String(session.id) === String(broadcast.id))) return;
    const baseline = broadcastBaselineRef.current;
    if (!baseline) return;
    if (sessionsQuery.status !== "success" || sessionsQuery.isStale) return;
    if (sessionsQuery.dataUpdatedAt <= baseline.updatedAt && sessions === baseline.data) return;
    broadcastBaselineRef.current = null;
    setBroadcast(null);
  }, [sessions, broadcast, sessionsQuery.status, sessionsQuery.isStale, sessionsQuery.dataUpdatedAt]);

  useEffect(() => {
    if (!item.nodes.some((node) => String(node.id) === selectedNodeId)) {
      setSelectedNodeId(String(item.nodes[0]?.id ?? ""));
    }
  }, [item.nodes, selectedNodeId]);

  const openWatch = useCallback(async (student, machine, node) => {
    if (!machine?.vmid) return;
    const machineName = node?.name || t("ClassWorkspacePage.vmFallbackName", { vmid: machine.vmid });
    if (String(node?.resource_type).toLowerCase() === "lxc") {
      setTerminal({ vmid: machine.vmid, name: `${student.full_name || student.email} · ${machineName}`, type: "lxc", status: "running" });
      return;
    }
    setWatching(true);
    try {
      const session = await ClassroomService.createSession({ vmid: machine.vmid, mode: "monitor", class_id: item.id });
      if (!mountedRef.current) {
        ClassroomService.stopSession(session.id).catch(() => {});
        return;
      }
      setWatch({
        sessionId: session.id,
        title: `${student.full_name || student.email} · ${machineName}`,
        controllerUserId: session.controller_user_id ?? null,
      });
    } catch (error) {
      toast.error(error?.message ?? t("ClassWorkspacePage.openWatchFailed"));
    } finally {
      setWatching(false);
    }
  }, [item.id, t, toast]);

  function closeWatch() {
    if (watch) ClassroomService.stopSession(watch.sessionId).catch(() => {});
    setWatch(null);
  }

  async function startBroadcast(vmid) {
    if (!vmid) return;
    setBroadcasting(true);
    try {
      const session = await ClassroomService.createSession({ vmid: Number(vmid), mode: "broadcast", class_id: item.id });
      /* 基準記成開始廣播當下的清單：開始後重抓失敗留著的舊清單不算數，
         只有之後成功抓回的新清單缺了這則廣播才清掉本地狀態 */
      broadcastBaselineRef.current = { updatedAt: sessionsQuery.dataUpdatedAt, data: sessionsQuery.data };
      setBroadcast(session);
      classroomCache.invalidateSessions();
      toast.success(t("ClassWorkspacePage.broadcastStartedMsg"));
    } catch (error) {
      toast.error(error?.message ?? t("ClassWorkspacePage.startBroadcastFailed"));
    } finally {
      setBroadcasting(false);
    }
  }

  async function stopBroadcast() {
    if (!broadcast) return;
    setBroadcasting(true);
    try {
      await ClassroomService.stopSession(broadcast.id);
      broadcastBaselineRef.current = null;
      setBroadcast(null);
      classroomCache.invalidateSessions();
      toast.success(t("ClassWorkspacePage.broadcastEndedMsg"));
    } catch (error) {
      /* 伺服器已結束這個 session 時 stop 會回 404，視為已結束而非失敗 */
      if (error?.status === 404) {
        broadcastBaselineRef.current = null;
        setBroadcast(null);
        classroomCache.invalidateSessions();
        toast.success(t("ClassWorkspacePage.broadcastAlreadyEndedMsg"));
        return;
      }
      toast.error(error?.message ?? t("ClassWorkspacePage.stopBroadcastFailed"));
    } finally {
      setBroadcasting(false);
    }
  }

  /* 整班開關機：和排程器一樣分小批送，整班一次送會超過後端上限與代理逾時 */
  async function runClassPower(action) {
    if (!classVmids.length || power) return;
    const label = action === "start" ? t("ClassWorkspacePage.classPowerStartBtn") : t("ClassWorkspacePage.classPowerShutdownBtn");
    if (action === "shutdown") {
      const ok = await confirm({
        title: t("ClassWorkspacePage.classPowerShutdownConfirmTitle"),
        message: t("ClassWorkspacePage.classPowerShutdownConfirmMessage", { count: classVmids.length }),
        confirmText: label,
        danger: true,
      });
      if (!ok) return;
    }
    setPower({ action, done: 0, total: classVmids.length });
    try {
      const result = await ResourcesService.batchActionInChunks(classVmids, action, {
        onProgress: ({ done, total }) => setPower({ action, done, total }),
      });
      const counts = batchOutcomeCounts(result);
      // 結果未知不是失敗：用 warning 說明仍在處理並立刻重抓狀態，失敗台數只算真正失敗的
      if (counts.unknown > 0) {
        const base = counts.failed > 0
          ? t("ClassWorkspacePage.classPowerPartialMsg", { label, succeeded: counts.succeeded, failed: counts.failed })
          : t("ClassWorkspacePage.classPowerDoneMsg", { label, count: counts.succeeded });
        toast.warning(withBatchUnknownNotice(t, base, counts.unknown));
        await classCache.invalidate(item.id);
      } else if (counts.failed) {
        toast.warning(t("ClassWorkspacePage.classPowerPartialMsg", { label, succeeded: counts.succeeded, failed: counts.failed }));
      } else {
        toast.success(t("ClassWorkspacePage.classPowerDoneMsg", { label, count: counts.succeeded }));
      }
    } finally {
      setPower(null);
    }
  }

  const selectedNode = item.nodes.find((node) => String(node.id) === selectedNodeId) ?? item.nodes[0];
  const cells = useMemo(() => item.students.map((student, index) => {
    const machine = student.machines.find((candidate) => String(candidate.machine_node_id) === String(selectedNode?.id));
    const runtime = usageByVmid[String(machine?.vmid)] ?? null;
    const state = machineRuntimeState(machine, runtime);
    return {
      student,
      machine,
      index,
      state,
      usage: state === "on" ? usageForMetric(runtime, metric) : null,
    };
  }), [item.students, metric, selectedNode?.id, usageByVmid]);

  const activeCells = cells.filter((cell) => cell.state === "on");
  const measuredCells = activeCells.filter((cell) => cell.usage !== null);
  const average = measuredCells.length ? Math.round(measuredCells.reduce((total, cell) => total + cell.usage, 0) / measuredCells.length) : null;
  const highUsage = measuredCells.filter((cell) => cell.usage >= HIGH_USAGE).length;
  const metricInfo = RESOURCE_METRICS[metric];
  const badgeText = usageStatus === "loading" ? t("ClassWorkspacePage.loadingLiveDataLabel") : usageStatus === "error" ? t("ClassWorkspacePage.updateFailedLabel") : t("ClassWorkspacePage.every10SecUpdateLabel");

  return <div className={styles.stack}>
    <section className={`${styles.card} ${styles.heatmapCard}`}>
      <div className={styles.heatmapHeader}>
        <div><h2>{t("ClassWorkspacePage.heatmapTitle")}</h2><p>{t("ClassWorkspacePage.heatmapDesc")}</p></div>
        <span className={usageStatus === "error" ? styles.failedBadge : styles.liveBadge}><MIcon name={usageStatus === "error" ? "sync_problem" : "sensors"} size={15} />{badgeText}</span>
      </div>

      <div className={styles.broadcastTools} data-guide="class-progress-broadcast"><MIcon name="sensors" size={18} /><strong>{t("ClassWorkspacePage.broadcastDemoLabel")}</strong><div className={styles.broadcastControls}>{broadcast ? <><span>{t("ClassWorkspacePage.broadcastInProgress")}</span><button type="button" className={styles.btnSecondary} disabled={broadcasting} onClick={stopBroadcast}>{t("ClassWorkspacePage.stopBroadcastBtn")}</button></> : <><select disabled={broadcasting || !sources.length} defaultValue="" onChange={(event) => { startBroadcast(event.target.value); event.target.value = ""; }}><option value="">{sourcesFailed ? t("ClassWorkspacePage.broadcastSourcesLoadFailedOption") : sources.length ? t("ClassWorkspacePage.selectRunningVmOption") : sourcesLoading ? t("ClassWorkspacePage.broadcastSourcesLoadingOption") : t("ClassWorkspacePage.noBroadcastVmOption")}</option>{sources.map((source) => <option key={source.vmid} value={source.vmid}>{source.name || t("ClassWorkspacePage.vmFallbackName", { vmid: source.vmid })}</option>)}</select>{sourcesFailed && <button type="button" className={styles.btnSecondary} onClick={() => sourcesLoad.retry()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button>}</>}</div></div>
      <div className={styles.broadcastTools} data-guide="class-progress-power"><MIcon name="power_settings_new" size={18} /><strong>{t("ClassWorkspacePage.classPowerLabel", { count: classVmids.length })}</strong><div className={styles.broadcastControls}><button type="button" className={styles.btnSecondary} disabled={!!power || !classVmids.length || item.status !== "active"} onClick={() => runClassPower("start")}><MIcon name="play_arrow" size={16} />{t("ClassWorkspacePage.classPowerStartBtn")}</button><button type="button" className={styles.btnDangerOutline} disabled={!!power || !classVmids.length || item.status !== "active"} onClick={() => runClassPower("shutdown")}><MIcon name="power_settings_new" size={16} />{t("ClassWorkspacePage.classPowerShutdownBtn")}</button>{power ? <span>{t("ClassWorkspacePage.classPowerProgress", { done: power.done, total: power.total })}</span> : <span>{t("ClassWorkspacePage.classPowerHint")}</span>}</div></div>

      <div className={styles.heatmapToolbar} data-guide="class-progress-toolbar">
        {/* 兩台以上才給分頁切換；只有一台時沒得選，只標出是哪台機器，不做成看起來能點的分頁卡 */}
        {/* 機器多台時用共用 SegmentedControl 切換（互斥選項），跟右邊的 CPU／RAM 切換同一種外觀 */}
        {item.nodes.length > 1 ? <SegmentedControl
          className={styles.machineSwitch}
          ariaLabel={t("ClassWorkspacePage.selectMachineAria")}
          value={String(selectedNode?.id ?? "")}
          onChange={(value) => setSelectedNodeId(value)}
          options={item.nodes.map((node) => ({
            value: String(node.id),
            label: node.name,
            icon: node.resource_type === "lxc" ? "terminal" : "dns",
          }))}
        /> : selectedNode && <div className={styles.machineSingle}>
          <MIcon name={selectedNode.resource_type === "lxc" ? "terminal" : "dns"} size={18} />
          <strong>{selectedNode.name}</strong>
          <span>{selectedNode.resource_type === "lxc" ? "LXC" : "VM"}</span>
        </div>}
        <SegmentedControl
          className={styles.metricSwitch}
          ariaLabel={t("ClassWorkspacePage.selectMetricAria")}
          value={metric}
          onChange={setMetric}
          options={Object.entries(RESOURCE_METRICS).map(([key, info]) => ({ value: key, label: info.label, icon: info.icon }))}
        />
      </div>

      {selectedNode && item.students.length ? <>
        {/* 統計數字在左、圖例在右：圖例跟它說明的數字與格子靠在一起，不再獨佔卡片最底下一列 */}
        <div className={styles.heatmapSummary}>
          <dl><div><dt>{t("ClassWorkspacePage.poweredOnLabel")}</dt><dd>{activeCells.length}<small>/{cells.length}</small></dd></div><div><dt>{t("ClassWorkspacePage.averageLabel")}</dt><dd>{average ?? "—"}{average !== null && <small>%</small>}</dd></div><div><dt>{t("ClassWorkspacePage.highLoadLabel")}</dt><dd>{highUsage}<small>{t("ClassWorkspacePage.highLoadPeopleUnit")}</small></dd></div></dl>
          <div className={styles.heatLegend} aria-label={t("ClassWorkspacePage.heatLegendAria")}>
            <span className={styles.heatLegendScale}>{t("ClassWorkspacePage.usageRateLabel")}<i className={styles.heatTile_low} /><i className={styles.heatTile_mid} /><i className={styles.heatTile_busy} /></span>
            <span><i className={styles.heatTile_high} />{t("ClassWorkspacePage.highLoadLegend", { percent: HIGH_USAGE })}</span>
            <span><i className={styles.heatTile_off} />{t("ClassWorkspacePage.offLabel")}</span>
            <span><i className={styles.heatTile_unknown} />{t("ClassWorkspacePage.noDataLabel")}</span>
          </div>
        </div>

        <HeatAttention cells={cells} nodeName={selectedNode.name} nodeType={selectedNode.resource_type} onWatch={openWatch} watching={watching} />

        <div className={styles.heatBoard}>
          <div className={styles.heatTiles} data-guide="class-progress-tiles" aria-label={`${selectedNode.name} ${metricInfo.label} ${t("ClassWorkspacePage.usageRateLabel")}`}>
            {cells.map(({ student, machine, index, state, usage }) => <StudentHeatTile
              key={student.id}
              canWatch={Boolean(machine?.vmid) && state === "on"}
              email={student.email}
              index={index}
              machine={machine}
              machineName={machine?.name}
              metricLabel={metricInfo.label}
              name={student.full_name || student.email || t("ClassWorkspacePage.studentFallbackName", { index: index + 1 })}
              nodeName={selectedNode.name}
              nodeType={selectedNode.resource_type}
              onWatch={openWatch}
              state={state}
              student={student}
              usage={usage}
              vmid={machine?.vmid}
              watching={watching}
            />)}
          </div>
        </div>
      </> : <EmptyState icon="grid_view" title={selectedNode ? t("ClassWorkspacePage.noStudentsInClassTitle") : t("ClassWorkspacePage.noClassroomMachinesTitle")} />}
    </section>
    {watch && <ClassroomWatchDialog sessionId={watch.sessionId} title={watch.title} canControl controllerUserId={watch.controllerUserId} currentUserId={currentUserId} onClose={closeWatch} />}
    {terminal && <TerminalDialog resource={terminal} onClose={() => setTerminal(null)} />}
  </div>;
}

export function LockedFeature({ section, status }) {
  const { t } = useTranslation("teaching");
  const label = section === "ai" ? t("ClassWorkspacePage.tabAiLabel") : section === "classroom" ? t("ClassWorkspacePage.tabClassroomLabel") : t("ClassWorkspacePage.studentMachinesLabel");
  const archived = status === "archived";
  return <section className={styles.lockedFeature} data-guide="class-locked"><span><MIcon name="lock" size={22} /></span><div><h2>{t(archived ? "ClassWorkspacePage.archivedFeatureTitle" : "ClassWorkspacePage.notYetAvailableTitle", { label })}</h2><p>{t(archived ? "ClassWorkspacePage.archivedFeatureDesc" : "ClassWorkspacePage.lockedFeatureDesc")}</p></div></section>;
}

export default function ClassWorkspacePage() {
  const { t } = useTranslation("teaching");
  const confirm = useConfirm();
  const toast = useToast();
  const { classId, section } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  /* 管理員補加學生不受上限限制（實際限制由後端把關） */
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  /* 每週內容有未存修改時，切分頁與返回都先確認（單獨渲染時沒有 Provider 就直接導頁） */
  const unsavedChanges = useUnsavedChangesOptional();
  const confirmLeave = unsavedChanges?.confirmLeave;
  async function selectTab(key) {
    if (key === tab) return;
    if (confirmLeave && !(await confirmLeave())) return;
    navigate(`/class-management/${classId}/${key}`);
  }
  async function goBack() {
    if (confirmLeave && !(await confirmLeave())) return;
    navigate("/class-management");
  }
  /* 建立班級第 5 步送出建機後帶著成功訊息導來這裡 */
  useRouteMessageToast();
  const classCache = useTeachingClassCacheUpdater();
  /* 班級走 TanStack Query：首次載不到才提示（背景刷新失敗沿用上一份）；各分頁的寫入回應寫回同一份快取 */
  const classQuery = useTeachingClassQuery(classId, { select: normalizeClass });
  const item = classQuery.data ?? null;
  /* 首載失敗後背景重試期間維持失敗畫面、不閃回載入中，同一個錯誤也不會每輪重跳 toast（見 useQueryView） */
  const classView = useQueryView(classQuery);
  const loading = classView.loading;
  const loadErrorMessage = classView.error
    ? classView.error.message ?? t("ClassWorkspacePage.loadClassFailed")
    : null;
  /* 審核／建機中追進度：3 秒一次、分頁隱藏時暫停、失敗就等下一輪（不提示）；
     每五輪那一次改請後端把建機結果寫回班級。進度回來的是整個班級，寫進班級快取，畫面跟著更新。
     可以上課後補加的學生機器在建、或建好但網路還沒套完時也一樣輪詢，但只讀進度、絕不 reconcile（會重算班級狀態） */
  const building = BUILDING_STATUSES.includes(item?.status);
  const polling = item ? provisionPolling(item, building) : NOT_POLLING;
  const provisionQuery = useClassProvisionStatusQuery(classId, {
    enabled: polling.poll,
    refetchInterval: polling.poll ? PROVISION_POLL_MS : false,
    reconcileEvery: polling.reconcile ? PROVISION_RECONCILE_EVERY : 0,
  });
  const provisionData = provisionQuery.data;
  const provisionUpdatedAt = provisionQuery.dataUpdatedAt;
  const classUpdatedAt = classQuery.dataUpdatedAt;
  useEffect(() => {
    /* 只收比班級快取新的進度：上次留在快取裡的舊進度不能蓋掉剛載入的班級 */
    if (provisionData === undefined || provisionUpdatedAt <= classUpdatedAt) return;
    classCache.setDetail(provisionData);
  }, [provisionData, provisionUpdatedAt, classUpdatedAt, classCache]);
  // 從班級連結（沒帶分頁）進來時：可以上課的班級直接進課堂監看；
  // 還在設定、建機、已封存的班級要看狀態面板，停在班級總覽。
  // 總覽分頁自己有 /overview 網址，點回總覽不會又被帶走。
  const landOnMonitor = !section && item?.status === "active";
  const tab = section === "classroom" ? "progress" : section ?? (landOnMonitor ? "progress" : "overview");
  const [provisioning, setProvisioning] = useState(false);
  const [recovering, setRecovering] = useState(false);
  const [lifecycleBusy, setLifecycleBusy] = useState(false);
  const [scheduleOpen, setScheduleOpen] = useState(false);
  const scheduleDialog = useDialogPresence(scheduleOpen);
  const [extendOpen, setExtendOpen] = useState(false);
  const extendDialog = useDialogPresence(extendOpen);
  /* 頁首「⋮」更多操作：共用 ActionMenu（portal、鍵盤、Esc 標成已處理、130ms 離場） */
  const [menuOpen, setMenuOpen] = useState(false);
  const classMenu = useDialogPresence(menuOpen, 130);
  const menuAnchorRef = useRef(null);
  const menuId = useId();
  /* 目前套用的教學環境：班級有環境就跟著班級（換了環境才更新），選環境時先換成選到的那個 */
  const envId = item?.course_environment?.id ? String(item.course_environment.id) : "";
  const [templateId, setTemplateId] = useState(envId);
  const [syncedEnvId, setSyncedEnvId] = useState(envId);
  if (envId !== syncedEnvId) {
    setSyncedEnvId(envId);
    if (envId) setTemplateId(envId);
  }
  const publishedQuery = usePublishedCourseEnvironmentsQuery();
  const templates = publishedQuery.data ?? EMPTY;
  /* 載入／錯誤狀態取自 useQueryView：背景重試期間不會先清空再變回來，同一個錯誤不會每輪重跳 toast；
     Machines 據此分清載入中、失敗與真的沒有已發布環境 */
  const publishedView = useQueryView(publishedQuery);
  const templatesErrorMessage = publishedView.error
    ? publishedView.error?.message ?? t("ClassWorkspacePage.loadPublishedCoursesFailed")
    : null;
  const template = templates.find((row) => row.id === templateId);

  /* 寫入回來的班級寫進快取（班級清單、容量預覽跟著過期），畫面從快取重新推導。
     回傳的 promise 在取消在途的讀取、寫進快取之後才完成（補加學生與重試會 await 它） */
  function refresh(result) {
    return classCache.update(result);
  }
  useEffect(() => {
    if (loadErrorMessage) toast.error(loadErrorMessage);
  }, [loadErrorMessage, toast]);
  useEffect(() => {
    if (templatesErrorMessage) toast.error(templatesErrorMessage);
  }, [templatesErrorMessage, toast]);
  // 直接顯示課堂監看之外，網址也換成 /progress，重新整理或加書籤才會停在同一頁
  useEffect(() => {
    if (landOnMonitor) navigate(`/class-management/${classId}/progress`, { replace: true });
  }, [landOnMonitor, classId, navigate]);
  async function provision() {
    const ok = await confirm({
      title: t("ClassWorkspacePage.submitReviewConfirmTitle"),
      message: t("ClassWorkspacePage.submitReviewConfirmMessage"),
      confirmText: t("ClassWorkspacePage.submitLabel"),
    });
    if (!ok) return;
    setProvisioning(true);
    try { refresh(await TeachingClassesService.provision(classId)); toast.success(t("ClassWorkspacePage.provisionSubmittedMsg")); }
    catch (reason) { toast.error(reason?.message ?? t("ClassWorkspacePage.provisionFailedMsg")); }
    finally { setProvisioning(false); }
  }

  async function retryFailed() {
    setRecovering(true);
    try {
      const result = await TeachingClassesService.retryFailed(classId);
      refresh(result);
      if (result.status === "active") toast.success(t("ClassWorkspacePage.topologyReappliedMsg"));
      else if (result.status === "provisioning") toast.info(t("ClassWorkspacePage.retryProvisioningMsg"));
      else toast.info(t("ClassWorkspacePage.retryPartialMsg"));
    } catch (reason) {
      /* 逾時不代表後端沒做：全班拓樸可能還在套用，重新抓班級狀態
         讓畫面跟上後端的進度，不要只跳錯誤讓老師以為失敗了 */
      if (reason?.timeout || reason?.status === 408) {
        await classCache.invalidate(classId);
        toast.info(t("ClassWorkspacePage.retryTimeoutMsg"));
      } else {
        toast.error(reason?.message ?? t("ClassWorkspacePage.retryFailedMsg"));
      }
    }
    finally { setRecovering(false); }
  }

  async function resetFailed() {
    const ok = await confirm({
      title: t("ClassWorkspacePage.backToEditConfirmTitle"),
      message: t("ClassWorkspacePage.resetConfirmMessage"),
      confirmText: t("ClassWorkspacePage.releaseAndReturnLabel"),
      danger: true,
    });
    if (!ok) return;
    setRecovering(true);
    try {
      refresh(await TeachingClassesService.resetFailed(classId));
      toast.success(t("ClassWorkspacePage.resetSuccessMsg"));
    } catch (reason) { toast.error(reason?.message ?? t("ClassWorkspacePage.resetFailedMsg")); }
    finally { setRecovering(false); }
  }

  async function extendClass(endDate) {
    setLifecycleBusy(true);
    try {
      refresh(await TeachingClassesService.extend(classId, endDate));
      setExtendOpen(false);
      toast.success(t("ClassWorkspacePage.extendedMsg", { endDate }));
    } catch (reason) { toast.error(reason?.message ?? t("ClassWorkspacePage.extendFailedMsg")); }
    finally { setLifecycleBusy(false); }
  }

  async function archiveClass() {
    const ok = await confirm({
      title: t("ClassWorkspacePage.archiveConfirmTitle"),
      message: t("ClassWorkspacePage.archiveConfirmMessage"),
      confirmText: t("ClassWorkspacePage.archiveAndReclaimBtn"),
      danger: true,
    });
    if (!ok) return;
    setLifecycleBusy(true);
    try {
      const result = await TeachingClassesService.archive(classId);
      refresh(result.class);
      const failed = result.reclaim?.failed?.length ?? 0;
      const held = result.reclaim?.mining_review_vmids?.length ?? 0;
      if (failed) toast.error(t("ClassWorkspacePage.archivedWithFailuresMsg", { count: failed }));
      else if (held) toast.info(t("ClassWorkspacePage.reclaimHeldForReviewMsg", { count: held }));
      else toast.success(t("ClassWorkspacePage.archivedSuccessMsg"));
    } catch (reason) { toast.error(reason?.message ?? t("ClassWorkspacePage.archiveFailedMsg")); }
    finally { setLifecycleBusy(false); }
  }

  async function reclaimClass() {
    setLifecycleBusy(true);
    try {
      const result = await TeachingClassesService.reclaim(classId, { force: true });
      /* 回收結果不帶班級：重抓這個班（重抓失敗沿用目前畫面，不當成回收失敗） */
      await classCache.invalidate(classId);
      const failed = result.failed?.length ?? 0;
      const held = result.mining_review_vmids?.length ?? 0;
      if (failed) toast.error(t("ClassWorkspacePage.reclaimStillFailedMsg", { count: failed }));
      else if (held) toast.info(t("ClassWorkspacePage.reclaimHeldForReviewMsg", { count: held }));
      else toast.success(t("ClassWorkspacePage.reclaimSuccessMsg"));
    } catch (reason) { toast.error(reason?.message ?? t("ClassWorkspacePage.reclaimFailedMsg")); }
    finally { setLifecycleBusy(false); }
  }

  if (loading) return <LoadingState fullPage text={t("ClassWorkspacePage.loadingClassText")} />;
  if (!item) {
    /* 只有 404（不存在）或 422（網址 id 格式錯誤）才是找不到班級；
       逾時、5xx、斷線等其他讀取失敗要顯示實際錯誤並提供重試，不可誤導成班級被刪 */
    const classErrorStatus = classView.error && typeof classView.error === "object" ? classView.error.status : undefined;
    if (classView.error && classErrorStatus !== 404 && classErrorStatus !== 422) {
      return <div className={styles.page}><button type="button" className={styles.backLink} onClick={goBack}><MIcon name="arrow_back" size={18} />{t("ClassWorkspacePage.backToClassManagementBtn")}</button><p className={styles.errorMessage}>{loadErrorMessage}</p><button type="button" className={styles.btnSecondary} onClick={() => classView.retry()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button></div>;
    }
    return <div className={styles.page}><button type="button" className={styles.backLink} onClick={goBack}><MIcon name="arrow_back" size={18} />{t("ClassWorkspacePage.backToClassManagementBtn")}</button><p className={styles.errorMessage}>{t("ClassWorkspacePage.classNotFoundText")}</p></div>;
  }
  const postUnavailable = POST_ACTIVE_TABS.includes(tab) && item.status !== "active";
  // 已封存的班級沒有任何可用選項，就不要留一顆會打開空選單的按鈕；
  // 「重試回收」已經是狀態面板的行動。
  const canEditSchedule = item.status === "planning";
  const canManageLifecycle = item.status !== "archived";

  return <div className={styles.page}>
    <PageHeader
      eyebrow={item.location ? `${item.term} · ${item.location}` : item.term}
      title={item.name}
      subtitle={classSubtitle(item, t)}
    >
      <div className={styles.pageActions}>
        <button type="button" className={`${styles.btnSecondary} ${styles.backBtn}`} onClick={goBack}><MIcon name="arrow_back" size={18} />{t("ClassWorkspacePage.backToClassManagementBtn")}</button>
        {(canEditSchedule || canManageLifecycle) && <button
          type="button"
          ref={menuAnchorRef}
          className={styles.headerMenuBtn}
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          aria-controls={menuOpen ? menuId : undefined}
          aria-label={t("ClassWorkspacePage.moreActionsAria")}
          title={t("ClassWorkspacePage.moreActionsAria")}
          onClick={() => setMenuOpen((open) => !open)}
        ><MIcon name="more_vert" size={19} /></button>}
        {classMenu.open && <ActionMenu
          id={menuId}
          anchorRef={menuAnchorRef}
          ariaLabel={t("ClassWorkspacePage.moreActionsAria")}
          closing={classMenu.closing}
          onClose={() => setMenuOpen(false)}
          items={[
            canEditSchedule && { key: "schedule", icon: "edit_calendar", label: t("ClassWorkspacePage.editScheduleBtn"), onSelect: () => setScheduleOpen(true) },
            /* 選單上寫清楚延長什麼（跟對話框標題同一句）；對話框裡的送出鈕仍是「延長」 */
            canManageLifecycle && { key: "extend", icon: "event_repeat", label: t("ClassWorkspacePage.extendDialogTitle"), onSelect: () => setExtendOpen(true) },
            canManageLifecycle && { key: "archive", icon: "archive", label: t("ClassWorkspacePage.archiveAndReclaimBtn"), onSelect: archiveClass, danger: true, disabled: lifecycleBusy, separatorBefore: true },
          ].filter(Boolean)}
        />}
      </div>
    </PageHeader>
    <ClassWorkflowStepper item={item} activeKey={tab} onSelect={selectTab} />
    <div className={styles.workspaceContent}>
      {tab === "overview" && <Overview item={item} template={template} onProvision={provision} onNavigate={selectTab} onRetry={retryFailed} onReset={resetFailed} onReclaim={reclaimClass} provisioning={provisioning} recovering={recovering} lifecycleBusy={lifecycleBusy} />}
      {tab === "students" && <Students item={item} isAdmin={isAdmin} onRefresh={refresh} />}
      {tab === "weekly" && <WeeklyContent item={item} onRefresh={refresh} />}
      {tab === "machines" && <Machines item={item} templates={templates} template={template} onRefresh={refresh} onTemplate={setTemplateId} createdTemplateId={location.state?.createdTemplateId} templatesLoading={publishedView.loading} templatesError={templatesErrorMessage} onRetryTemplates={publishedView.retry} />}
      {postUnavailable && <LockedFeature section={tab} status={item.status} />}
      {tab === "progress" && !postUnavailable && <StudentMachines item={item} currentUserId={user?.id} />}
      {!TABS.some(([key]) => key === tab) && <LockedFeature section={tab} status={item.status} />}
    </div>
    {scheduleDialog.open && <ClassCreateDialog item={item} closing={scheduleDialog.closing} onClose={() => setScheduleOpen(false)} onUpdated={(result) => { refresh(result); setScheduleOpen(false); toast.success(t("ClassWorkspacePage.scheduleUpdatedMsg")); }} />}
    {extendDialog.open && <ExtendDialog item={item} closing={extendDialog.closing} busy={lifecycleBusy} onClose={() => setExtendOpen(false)} onExtend={extendClass} />}
  </div>;
}
