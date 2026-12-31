import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./BatchReviewPage.module.scss";
import MIcon from "../../../components/MIcon";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import Collapse from "../../../components/Collapse/Collapse";
import { BatchProvisionService } from "../../../services/batchProvision";
import {
  useAllBatchProvisionQuery,
  useBatchProvisionCacheUpdater,
  useRecurrencePreviewQuery,
} from "../../../queries/batchProvision";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { useLoadError } from "../../../hooks/useQueryLoadState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import PageHeader from "../../../components/PageHeader/PageHeader";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import DataToolbar from "../../../components/DataToolbar/DataToolbar";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import { formatShortDateTime } from "../../../utils/formatDate";
import { describeSchedule } from "../../../utils/classSchedule";

/* 這些 hook 的回傳值會進 useMemo 的相依陣列，
   必須 useMemo 固定身分，否則篩選結果每次 render 都要重算 */
function useTabs() {
  const { t } = useTranslation("resource");
  return useMemo(() => [
    { key: "pending", label: t("BatchReviewPage.tabPending") },
    { key: "approved", label: t("BatchReviewPage.tabApproved") },
    { key: "rejected", label: t("BatchReviewPage.tabRejected") },
    { key: "all", label: t("BatchReviewPage.tabAll") },
  ], [t]);
}

function useStatusMeta() {
  const { t } = useTranslation("resource");
  return useMemo(() => ({
    pending_review: { label: t("BatchReviewPage.statusPendingReview"), tone: "info" },
    approved:       { label: t("BatchReviewPage.statusApproved"), tone: "success" },
    rejected:       { label: t("BatchReviewPage.statusRejected"), tone: "danger" },
    cancelled:      { label: t("BatchReviewPage.statusCancelled"), tone: "muted" },
    pending:        { label: t("BatchReviewPage.statusPending"), tone: "info" },
    running:        { label: t("BatchReviewPage.statusRunning"), tone: "info" },
    completed:      { label: t("BatchReviewPage.statusCompleted"), tone: "success" },
    failed:         { label: t("BatchReviewPage.statusFailed"), tone: "danger" },
  }), [t]);
}

/* 批次任務狀態 → 審核分頁；cancelled 只出現在「全部」 */
const REVIEW_STATUS_BY_STATUS = {
  pending_review: "pending",
  approved: "approved",
  pending: "approved",
  running: "approved",
  completed: "approved",
  failed: "approved",
  rejected: "rejected",
  cancelled: "other",
};

function shortTime(value, t) {
  return formatShortDateTime(value, t("BatchReviewPage.notSet"));
}

function specLabel(spec, resourceType, t) {
  if (!spec) return "-";
  const isLxc = resourceType === "lxc";
  const diskSize = isLxc ? spec.rootfs_size : spec.disk_size;
  const disk = isLxc
    ? t("BatchReviewPage.rootfsLabel", { size: diskSize ?? 0 })
    : t("BatchReviewPage.diskLabel", { size: diskSize ?? 0 });
  if (!spec.cores && !spec.memory) return disk;
  return t("BatchReviewPage.specSummary", {
    cores: spec.cores ?? "-",
    memory: spec.memory ? (spec.memory / 1024).toFixed(1) : "-",
    disk,
  });
}

function osLabel(spec, t) {
  if (!spec) return t("BatchReviewPage.notSet");
  /* os_info 是老師取的機器名（給學生清單顯示用），不是作業系統或範本來源；
     來源只能從範本名稱、ostemplate、template_id 或 vm_template_id 看 */
  return (
    spec.template_name ||
    spec.ostemplate ||
    (spec.template_id ? `Template #${spec.template_id}` : null) ||
    spec.vm_template_id ||
    t("BatchReviewPage.notSet")
  );
}

function uniqueJoin(values) {
  return [...new Set(values.filter(Boolean))].join(" ・ ");
}

function toRow(jobs, t) {
  const first = jobs[0];
  const resourceTypes = [...new Set(jobs.map((job) => job.resource_type).filter(Boolean))];

  return {
    /* 同一批次一起審核，reviewed_at 與 reviewer_id 相同；不同送審輪次不同，
       列 id 也要帶上，否則不同輪次的歷史紀錄會共用同一個 key */
    id: `class-${first.teaching_class_id}-${first.status}-${first.reviewed_at ?? "unreviewed"}-${first.reviewer_id ?? "none"}`,
    jobs,
    classId: first.teaching_class_id,
    className: first.teaching_class_name ?? null,
    status: first.status,
    reviewStatus: REVIEW_STATUS_BY_STATUS[first.status] ?? "other",
    /* 班級只有一個機器節點時，標題用它的主機名稱前綴 */
    title:
      jobs.length > 1
        ? t("BatchReviewPage.classGroupLabel", {
            className: first.teaching_class_name ?? t("BatchReviewPage.defaultClassName"),
            count: jobs.length,
          })
        : first.hostname_prefix,
    applicant:
      first.initiated_by_name || first.initiated_by_email || t("BatchReviewPage.unknownUser"),
    applicantSubtext: first.initiated_by_email || "-",
    resourceTypeText: resourceTypes.map((type) => type.toUpperCase()).join(" / ") || "-",
    /* 班級批次的每個機器節點規格可能不同，逐一列出才不會只看到第一台 */
    specText: uniqueJoin(jobs.map((job) => specLabel(job.spec, job.resource_type, t))),
    osText: uniqueJoin(jobs.map((job) => osLabel(job.spec, t))),
    /* 老師取的機器名（spec.os_info）另外一列顯示，不混進作業系統／範本 */
    machineNameText: uniqueJoin(jobs.map((job) => job.spec?.os_info)),
    total: jobs.reduce((sum, job) => sum + (job.total ?? 0), 0),
    done: jobs.reduce((sum, job) => sum + (job.done ?? 0), 0),
    failed: jobs.reduce((sum, job) => sum + (job.failed_count ?? 0), 0),
    tasks: jobs.flatMap((job) => job.tasks ?? []),
    /* 開機–關機跟著班級的每週時段走（一週可以好幾段、各段時間不同），同一個班級的批次都一樣 */
    scheduleSlots: first.schedule_slots ?? [],
    bootLeadMinutes: first.boot_lead_minutes,
    shutdownGraceMinutes: first.shutdown_grace_minutes,
    previewJobId: first.id,
    createdAt: jobs.map((job) => job.created_at).sort()[0],
    reviewedAt: first.reviewed_at,
    reviewer: first.reviewer_email,
    reviewComment: first.review_comment,
  };
}

/** 批次一定屬於某個班級（後端的 teaching_class_id 必填）；
    同一批次一起審核的機器節點併成一列（本來就是一起核准的）。
    同一批次的 job 審核時寫同一個 reviewed_at 與 reviewer_id；被駁回重送的
    新一輪會有不同的審核時間與審核人，只用班級＋狀態分組會把不同輪次併成
    一列、台數加倍、舊的審核備註看不到。待審核的還沒審核時間，維持合併 */
function buildRows(jobs, t) {
  const classGroups = new Map();

  for (const job of jobs) {
    const key = `${job.teaching_class_id}::${job.status}::${job.reviewed_at ?? ""}::${job.reviewer_id ?? ""}`;
    const group = classGroups.get(key) ?? [];
    group.push(job);
    classGroups.set(key, group);
  }
  const rows = [...classGroups.values()].map((group) => toRow(group, t));

  return rows.sort(
    (a, b) => new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime(),
  );
}

function StatusBadge({ status }) {
  const statusMeta = useStatusMeta();
  const meta = statusMeta[status] ?? { label: status ?? "-", tone: "muted" };
  return <span className={`${styles.badge} ${styles[`badge_${meta.tone}`]}`}>{meta.label}</span>;
}

function EmptyState({ onClearSearch }) {
  const { t } = useTranslation("resource");
  return <SharedEmptyState icon="library_add_check" title={t("BatchReviewPage.emptyTitle")}
    action={onClearSearch && <button type="button" className={styles.btnSecondary} onClick={onClearSearch}><MIcon name="search_off" size={16} />{t("EmptyState.clearSearch", { ns: "common" })}</button>} />;
}

function InfoRow({ label, value }) {
  return (
    <div className={styles.infoRow}>
      <span>{label}</span>
      <strong>{value || "-"}</strong>
    </div>
  );
}

function ProgressInline({ done, failed, total }) {
  const d = total ? (done / total) * 100 : 0;
  const f = total ? (failed / total) * 100 : 0;
  return (
    <div className={styles.progressInline}>
      <div className={styles.progressBar}>
        <div className={styles.progressApproved} style={{ width: `${d}%` }} />
        <div className={styles.progressRejected} style={{ width: `${f}%` }} />
      </div>
      <span className={styles.progressLabel}>
        {done}/{total}
      </span>
    </div>
  );
}

/* 後端 /batch-provision/ 的 limit 上限 */
const BATCH_LIST_LIMIT = 200;
/* 列表只回最新 N 筆（不分狀態），待審核另外用狀態篩選抓一次再合併，
   否則比最新 N 筆還舊的待審批次會整個看不到、也審不了 */
const RECENT_PARAMS = Object.freeze({ limit: BATCH_LIST_LIMIT });
const PENDING_PARAMS = Object.freeze({ status: "pending_review", limit: BATCH_LIST_LIMIT });
/* 週期排程預覽取幾段時段（與 service 預設相同） */
const PREVIEW_COUNT = 5;
/* 後端的上限（schemas/batch_provision.py 的 review_comment）；輸入時就擋住，不必等送出才報錯。
   接近上限才在標籤右側顯示字數（比照 AI 導師檢查的回覆），貼上長文被截掉時看得出來 */
const REVIEW_COMMENT_MAX_LENGTH = 500;
const REVIEW_COMMENT_COUNTER_FROM = 450;
const NO_JOBS = Object.freeze([]);

function filterByTab(rows, tab) {
  if (tab === "all") return rows;
  return rows.filter((row) => row.reviewStatus === tab);
}

export default function BatchReviewPage() {
  const { t } = useTranslation("resource");
  const tabs = useTabs();
  const statusMeta = useStatusMeta();
  const toast = useToast();
  const confirm = useConfirm();

  const [activeTab, setActiveTab] = useState("pending");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  /* 審核送出期間使用者可能改點別列，送出完成時要以當下的選取為準，
     不能用送出時的閉包值判斷 */
  const selectedIdRef = useRef(selectedId);
  useEffect(() => { selectedIdRef.current = selectedId; }, [selectedId]);
  /* 切換列時詳情欄捲回頂端，避免殘留上一筆的捲動位置 */
  const detailScrollRef = useRef(null);
  const detailPaneRef = useRef(null);
  /* 視窗小於 992px 時版面是單欄，詳情排在整份清單後面、也不會自己捲動，
     選取後要把詳情捲進畫面，否則只有列的底色變了、核准鈕還在清單最底下 */
  const scrollDetailIntoView = () => {
    if (!window.matchMedia?.("(max-width: 991.98px)")?.matches) return;
    detailPaneRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  };
  useEffect(() => {
    detailScrollRef.current?.scrollTo({ top: 0 });
    if (selectedId) scrollDetailIntoView();
  }, [selectedId]);
  const [comment, setComment] = useState("");
  const [reviewing, setReviewing] = useState(false);
  /* 開合與資料分開存：收合時保留已抓的時段（在 query 快取裡），收合動畫才有內容可收、再展開也不用重抓 */
  const [openPreviews, setOpenPreviews] = useState({});
  const batchCache = useBatchProvisionCacheUpdater();

  /* 清單走 TanStack Query：最新 N 筆＋全部待審兩份快取，背景 30 秒刷新、分頁隱藏時暫停。
     同一份快取同時只會有一個請求在路上；審核後的重抓會取消審核前送出、還在路上的背景刷新，
     舊快照（還是待審核）不會蓋掉新清單 */
  const recentQuery = useAllBatchProvisionQuery(RECENT_PARAMS);
  const pendingQuery = useAllBatchProvisionQuery(PENDING_PARAMS);
  /* 結果物件是存取追蹤的：兩份查詢用到的欄位都先無條件讀出來，短路判斷才不會漏追蹤 */
  const recentJobs = recentQuery.data;
  const pendingJobs = pendingQuery.data;
  /* 首載失敗看各自的 useLoadError：沒資料時 v5 每次重抓都把 status 改回 pending、清掉 error，
     看 isError／isFetching 的錯誤畫面會在每次背景重試時閃回載入中 */
  const recentLoad = useLoadError(recentQuery);
  const pendingLoad = useLoadError(pendingQuery);
  const listFailure = recentLoad.error ?? pendingLoad.error;
  /* 只有「還沒有任何資料」時才顯示載入／錯誤；背景刷新失敗沿用上一筆資料 */
  const noData = recentJobs === undefined || pendingJobs === undefined;
  const failed = noData && Boolean(listFailure);
  const loading = noData && !failed;
  const error = failed ? (listFailure?.message ?? t("Error.generic", { ns: "common" })) : "";
  /* 手動重試要呼叫兩個 useLoadError 的 retry()：它會重設基準，畫面才回到載入中；
     只 invalidate 的話錯誤會一直保留在畫面上，看不出有在重試 */
  const retryList = () => {
    recentLoad.retry();
    pendingLoad.retry();
  };

  const batches = useMemo(() => {
    if (noData) return NO_JOBS;
    const byId = new Map();
    for (const job of [
      ...(Array.isArray(pendingJobs) ? pendingJobs : []),
      ...(Array.isArray(recentJobs) ? recentJobs : []),
    ]) {
      byId.set(job.id, job);
    }
    return [...byId.values()];
  }, [noData, pendingJobs, recentJobs]);

  useEffect(() => { setComment(""); }, [activeTab]);

  const reviewRows = useMemo(() => buildRows(batches, t), [batches, t]);
  const rows = useMemo(() => filterByTab(reviewRows, activeTab), [reviewRows, activeTab]);

  const visibleRows = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((row) =>
      [
        row.title,
        row.applicant,
        row.applicantSubtext,
        row.className,
        row.resourceTypeText,
        statusMeta[row.status]?.label,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase()
        .includes(q),
    );
  }, [rows, query, statusMeta]);

  /* 只顯示使用者明確點選的那筆；審核後或切分頁清單變動時不能悄悄換成第一筆，
     否則審核者按下核准的可能是一筆自己沒看過的申請 */
  const selected = useMemo(
    () => visibleRows.find((row) => row.id === selectedId) ?? null,
    [visibleRows, selectedId],
  );

  /* 分頁角標：各審核狀態筆數（total 含 cancelled 等 other，僅顯示於「全部」） */
  const stats = useMemo(() => {
    const pending = reviewRows.filter((row) => row.reviewStatus === "pending").length;
    const approved = reviewRows.filter((row) => row.reviewStatus === "approved").length;
    const rejected = reviewRows.filter((row) => row.reviewStatus === "rejected").length;
    return { total: reviewRows.length, pending, approved, rejected };
  }, [reviewRows]);

  /* 週期排程預覽：點「查看時段」才載入（query 只讀快取不自動抓），抓過的留在快取，
     再展開或切回同一筆不用重抓。preview：undefined（還沒抓／抓失敗）| "loading" | [start, end][] */
  const previewQuery = useRecurrencePreviewQuery(selected?.previewJobId, PREVIEW_COUNT, { enabled: false });
  const previewData = previewQuery.data;
  const previewFetching = previewQuery.isFetching;
  const preview = previewData !== undefined
    ? (previewData?.windows ?? [])
    : (previewFetching ? "loading" : undefined);

  const togglePreview = async (jobId) => {
    if (openPreviews[jobId]) {
      setOpenPreviews((p) => ({ ...p, [jobId]: false }));
      return;
    }
    if (Array.isArray(preview)) {
      setOpenPreviews((p) => ({ ...p, [jobId]: true }));
      return;
    }
    try {
      await batchCache.loadRecurrencePreview(jobId, PREVIEW_COUNT);
      /* 先讓清單以收合狀態渲染一幀，下一幀再展開，首次載入才有展開動畫 */
      window.requestAnimationFrame(() => setOpenPreviews((p) => ({ ...p, [jobId]: true })));
    } catch (e) {
      toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    }
  };

  const submitReview = async (decision) => {
    if (!selected || reviewing || selected.reviewStatus !== "pending") return;
    const target = t("BatchReviewPage.reviewTargetClass", {
      className: selected.className ?? t("BatchReviewPage.defaultClassName"),
      count: selected.jobs.length,
    });
    const approved = decision === "approved";
    const ok = await confirm({
      title: approved ? t("BatchReviewPage.approveTitle") : t("BatchReviewPage.rejectTitle"),
      message: approved
        ? t("BatchReviewPage.approveMessage", { target })
        : t("BatchReviewPage.rejectMessage", { target }),
      confirmText: approved ? t("BatchReviewPage.approve") : t("BatchReviewPage.reject"),
      danger: !approved,
    });
    if (!ok) return;

    const reviewedId = selected.id;
    setReviewing(true);
    try {
      /* 帶上畫面看到的 job 清單：後端比對目前待審的 job，不一致就拒絕，
         避免審核者在確認視窗開著時被換掉一輪、卻核准了沒看過的內容 */
      const body = {
        decision,
        review_comment: comment.trim() || null,
        job_ids: selected.jobs.map((job) => job.id),
      };
      /* 審核以班級為單位：同一個班級目前待審的機器節點一起處理 */
      await BatchProvisionService.reviewClass(selected.classId, body);
      toast.success(
        approved ? t("BatchReviewPage.approvedToast") : t("BatchReviewPage.rejectedToast"),
      );
      /* 送出期間若已改點別列，保留新的選取；備註也只在仍是同一列時才清空 */
      setSelectedId((current) => (current === reviewedId ? null : current));
      if (selectedIdRef.current === reviewedId) setComment("");
      /* 背景重抓（畫面沿用現有資料不閃載入）；重抓完才解除 reviewing，剛審過的那筆更新前不能再按一次 */
      await batchCache.invalidate();
    } catch (e) {
      toast.error(e?.message ?? t("BatchReviewPage.actionFailed"));
      /* 409：畫面上的 job 已被換掉，重新抓清單讓審核者看到目前的內容 */
      if (e?.status === 409) await batchCache.invalidate();
    } finally {
      setReviewing(false);
    }
  };

  const isPending = selected?.reviewStatus === "pending";
  const previewOpen = selected ? Boolean(openPreviews[selected.previewJobId]) : false;

  /* 展開後把清單捲進可視範圍（nearest = 只捲必要的最小距離），滑鼠不用再滾 */
  const recurListRef = useRef(null);
  useEffect(() => {
    if (!previewOpen) return undefined;
    // 等收合動畫（0.22s）跑完、高度到位後再捲，才不會捲不到底
    const timer = window.setTimeout(() => {
      recurListRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }, 240);
    return () => window.clearTimeout(timer);
  }, [previewOpen]);

  return (
    <div className={styles.page}>
      <PageHeader
        title={t("BatchReviewPage.pageTitle")}
      />

      {/* 跟一般審核同一套工具列：分段切換與搜尋同為 36px */}
      <DataToolbar>
        <SegmentedControl
          options={tabs.map(({ key, label }) => ({
            value: key,
            label,
            badge: key === "all" ? stats.total : (stats[key] ?? 0),
            buttonProps: key === "pending" ? { "data-guide-tab": "batch-review-pending" } : undefined,
          }))}
          value={activeTab}
          onChange={setActiveTab}
          ariaLabel={t("BatchReviewPage.tabsAriaLabel")}
        />

        <ToolbarSearch
          value={query}
          onChange={setQuery}
          placeholder={t("BatchReviewPage.searchPlaceholder")}
          data-guide="batch-review-search"
        />
      </DataToolbar>

      <div className={styles.content}>
        <div className={styles.reviewGrid}>
          <section className={styles.listPane} data-guide="batch-review-list">
            {loading ? (
              <LoadingState text={t("BatchReviewPage.loadingBatches")} />
            ) : error ? (
              <div className={styles.stateBox}>
                <span>{error}</span>
                <button
                  type="button"
                  className={styles.btnSecondary}
                  disabled={recentQuery.isFetching || pendingQuery.isFetching}
                  onClick={retryList}
                >
                  {t("BatchReviewPage.retry")}
                </button>
              </div>
            ) : visibleRows.length === 0 ? (
              <EmptyState onClearSearch={query.trim() ? () => setQuery("") : undefined} />
            ) : (
              <div className={styles.list}>
                {visibleRows.map((row) => (
                  <button
                    key={row.id}
                    type="button"
                    className={`${styles.row} ${selected?.id === row.id ? styles.rowActive : ""}`}
                    data-guide="batch-review-row"
                    onClick={() => {
                      /* 再點目前這一列選取沒變：備註不能被清空，effect 也不會再跑，
                         窄版要直接捲回詳情，否則看完捲回清單後再點也不會捲過去 */
                      if (row.id === selectedId) {
                        scrollDetailIntoView();
                        return;
                      }
                      setSelectedId(row.id);
                      setComment("");
                    }}
                  >
                    <div className={styles.rowIcon}>
                      <MIcon name="school" size={20} />
                    </div>
                    <div className={styles.rowMain}>
                      <span className={styles.rowName}>{row.title}</span>
                      <span className={styles.rowMeta}>
                        {t("BatchReviewPage.rowMeta", {
                          count: row.total,
                          applicant: row.applicant,
                        })}
                      </span>
                    </div>
                    <div className={styles.rowSide}>
                      <StatusBadge status={row.status} />
                      <span className={styles.rowTime}>{shortTime(row.createdAt, t)}</span>
                    </div>
                  </button>
                ))}
              </div>
            )}
          </section>

          <section className={styles.detailPane} data-guide="batch-review-detail" ref={detailPaneRef}>
            {!selected ? (
              <div className={styles.stateBox}>{t("BatchReviewPage.selectABatch")}</div>
            ) : (
              <>
                <div className={styles.detailScroll} ref={detailScrollRef}>
                  <div className={styles.detailHeader}>
                    <h2>{selected.title}</h2>
                    <p>{selected.applicant}</p>
                  </div>

                  <div className={styles.infoGrid}>
                    <InfoRow
                      label={t("BatchReviewPage.infoLabelType")}
                      value={t("BatchReviewPage.typeClassBatch")}
                    />
                    <InfoRow label={t("BatchReviewPage.infoLabelCourse")} value={selected.className} />
                    <InfoRow
                      label={t("BatchReviewPage.infoLabelResourceType")}
                      value={selected.resourceTypeText}
                    />
                    <InfoRow
                      label={t("BatchReviewPage.infoLabelVmCount")}
                      value={String(selected.total)}
                    />
                    <InfoRow label={t("BatchReviewPage.infoLabelSpec")} value={selected.specText} />
                    <InfoRow label={t("BatchReviewPage.infoLabelOs")} value={selected.osText} />
                    <InfoRow label={t("BatchReviewPage.infoLabelMachineName")} value={selected.machineNameText} />
                    <InfoRow
                      label={t("BatchReviewPage.infoLabelSubmittedAt")}
                      value={shortTime(selected.createdAt, t)}
                    />
                    <InfoRow
                      label={t("BatchReviewPage.infoLabelApplicantEmail")}
                      value={selected.applicantSubtext}
                    />
                  </div>

                  <div className={styles.reasonBox}>
                    <span>{t("BatchReviewPage.progressLabel")}</span>
                    <ProgressInline
                      done={selected.done}
                      failed={selected.failed}
                      total={selected.total}
                    />
                    {selected.failed > 0 && (
                      <p className={styles.failedNote}>
                        {t("BatchReviewPage.failedCount", { count: selected.failed })}
                      </p>
                    )}
                  </div>

                  {selected.scheduleSlots.length > 0 && (
                    <div className={styles.reasonBox}>
                      <span>{t("BatchReviewPage.recurChipLabel")}</span>
                      <p className={styles.ruleHuman}>{describeSchedule(selected.scheduleSlots)}</p>
                      <p className={styles.ruleText}>
                        {t("BatchReviewPage.recurBootWindow", { lead: selected.bootLeadMinutes, grace: selected.shutdownGraceMinutes })}
                      </p>
                      <button
                        type="button"
                        className={styles.recurChip}
                        title={t("BatchReviewPage.recurChipTitle")}
                        onClick={() => togglePreview(selected.previewJobId)}
                      >
                        <MIcon name={preview === "loading" || previewOpen ? "expand_less" : "expand_more"} size={12} />
                        {t("BatchReviewPage.recurPreviewToggle")}
                      </button>
                      {preview === "loading" && (
                        <span className={styles.recurLoading}>
                          {t("BatchReviewPage.previewLoading")}
                        </span>
                      )}
                      {Array.isArray(preview) && (
                        /* gap 對應 .reasonBox 的 8px：收合時不多留一段空白 */
                        <Collapse ref={recurListRef} open={previewOpen} gap={8}>
                          <ul className={styles.recurWindows}>
                            {preview.length === 0 && <li>{t("BatchReviewPage.noScheduledWindows")}</li>}
                            {preview.map(([start, end]) => (
                              <li key={start}>
                                {shortTime(start, t)} ～ {shortTime(end, t)}
                              </li>
                            ))}
                          </ul>
                        </Collapse>
                      )}
                    </div>
                  )}

                  {selected.tasks.length > 0 && (
                    <div className={styles.reasonBox}>
                      <span>{t("BatchReviewPage.membersLabel", { count: selected.tasks.length })}</span>
                      <ul className={styles.memberList}>
                        {selected.tasks.map((task) => (
                          <li key={task.id}>
                            <span className={styles.memberName}>
                              {task.user_name || task.user_email || t("BatchReviewPage.unknownUser")}
                            </span>
                            <span className={styles.memberMeta}>
                              {task.vmid
                                ? `VMID ${task.vmid}`
                                : (statusMeta[task.status]?.label ?? task.status)}
                            </span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {!isPending && (selected.reviewComment || selected.reviewedAt) && (
                    <div className={styles.reasonBox}>
                      <span>
                        {t("BatchReviewPage.commentLabel")}
                        {selected.reviewedAt
                          ? t("BatchReviewPage.reviewedAtSuffix", {
                              time: shortTime(selected.reviewedAt, t),
                            })
                          : ""}
                      </span>
                      <p>{selected.reviewComment || t("BatchReviewPage.noReviewNote")}</p>
                      {selected.reviewer && (
                        <p className={styles.reviewerLine}>{selected.reviewer}</p>
                      )}
                    </div>
                  )}
                </div>

                {isPending && (
                  <div className={styles.reviewBar} data-guide="batch-review-decision">
                    <label className={styles.commentField}>
                      <span className={styles.commentHead}>
                        {t("BatchReviewPage.commentLabel")}
                        {comment.length > REVIEW_COMMENT_COUNTER_FROM && (
                          <small className={comment.length >= REVIEW_COMMENT_MAX_LENGTH ? styles.commentCountFull : styles.commentCount}>
                            {comment.length} / {REVIEW_COMMENT_MAX_LENGTH}
                          </small>
                        )}
                      </span>
                      <textarea
                        value={comment}
                        onChange={(event) => setComment(event.target.value)}
                        disabled={reviewing}
                        placeholder={t("BatchReviewPage.commentPlaceholder")}
                        maxLength={REVIEW_COMMENT_MAX_LENGTH}
                      />
                    </label>
                    <div className={styles.rowActions}>
                      <button
                        type="button"
                        className={styles.btnApprove}
                        disabled={reviewing}
                        onClick={() => submitReview("approved")}
                      >
                        {t("BatchReviewPage.approve")}
                      </button>
                      <button
                        type="button"
                        className={styles.btnReject}
                        disabled={reviewing}
                        onClick={() => submitReview("rejected")}
                      >
                        {t("BatchReviewPage.reject")}
                      </button>
                    </div>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}
