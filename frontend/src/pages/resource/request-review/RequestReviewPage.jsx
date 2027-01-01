import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./RequestReviewPage.module.scss";
import MIcon from "../../../components/MIcon";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import { useQueryClient } from "@tanstack/react-query";
import { useToast } from "../../../hooks/useToast";
import { useLoadError, useQueryView } from "../../../hooks/useQueryLoadState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import {
  SpecChangeRequestsService,
  gpuListLabel,
  gpuMoveTargetNode,
  isDirectSpecRequest,
} from "../../../services/specChangeRequests";
import { VmRequestsService } from "../../../services/vmRequests";
import { CONSUMED_REQUEST_MARKERS } from "../../../services/pendingResources";
import {
  useAllVmRequestsQuery,
  useVmRequestCacheUpdater,
  useVmRequestReviewContextQuery,
} from "../../../queries/vmRequests";
import { useAllSpecChangeRequestsQuery, useSpecChangeRequestCacheUpdater } from "../../../queries/specChangeRequests";
import PageHeader from "../../../components/PageHeader/PageHeader";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import DataToolbar from "../../../components/DataToolbar/DataToolbar";
import BatchBar, { BatchAction, BatchDivider } from "../../../components/DataToolbar/BatchBar";
import BatchReviewDialog from "../../../components/BatchReviewDialog/BatchReviewDialog";
import SelectCheckbox from "../../../components/DataToolbar/SelectCheckbox";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import useDialogPresence from "../../../hooks/useDialogPresence";
import useRowSelection from "../../../hooks/useRowSelection";
import { formatShortDateTime } from "../../../utils/formatDate";
import { runBatch } from "../../../utils/runBatch";
import { browserTimeZone } from "../../../utils/timeZone";

function useTabs() {
  const { t } = useTranslation("resource");
  return useMemo(() => [
    { key: "pending", label: t("RequestReviewPage.tabPending") },
    { key: "approved", label: t("RequestReviewPage.tabApproved") },
    { key: "rejected", label: t("RequestReviewPage.tabRejected") },
    { key: "expired", label: t("RequestReviewPage.tabExpired") },
    { key: "all", label: t("RequestReviewPage.tabAll") },
  ], [t]);
}

/* 主 badge 只反映審核者的決策結果（#4）：准／不准／還沒定，
   加上申請自身的取消與過期。核准後的執行進度是申請人的事，降為次要灰字。 */
function useStatusMeta() {
  const { t } = useTranslation("resource");
  return useMemo(() => ({
    pending: { label: t("RequestReviewPage.statusPending"), tone: "info" },
    approved: { label: t("RequestReviewPage.statusApproved"), tone: "success" },
    rejected: { label: t("RequestReviewPage.statusRejected"), tone: "danger" },
    cancelled: { label: t("RequestReviewPage.statusCancelled"), tone: "muted" },
    expired: { label: t("RequestReviewPage.statusExpired"), tone: "muted" },
  }), [t]);
}

/** 規格調整核准後的套用進度（列表次要資訊用；未核准回傳 null） */
function specProgressLabel(request, t) {
  if (request.status !== "approved") return null;
  switch (request.apply_status) {
    case "applied":
      return t("RequestReviewPage.statusApplied");
    case "applying":
      return t("RequestReviewPage.statusApplying");
    case "failed":
      return t("RequestReviewPage.statusApplyFailed");
    case "interrupted":
      return t("RequestReviewPage.statusApplyInterrupted");
    default:
      return t("RequestReviewPage.statusAwaitingApply");
  }
}

/* 申請人姓名底下的次要資訊（信箱）：和姓名相同或沒有內容時不重複顯示 */
function applicantSubtext(request) {
  return request.userSubtext && request.userSubtext !== request.user && request.userSubtext !== "-"
    ? request.userSubtext
    : null;
}


/* 超長文字預設收合成 4 行，實際有被裁掉才顯示展開按鈕 */
function ExpandableText({ text }) {
  const { t } = useTranslation("resource");
  const [expanded, setExpanded] = useState(false);
  const [clampable, setClampable] = useState(false);
  const textRef = useRef(null);

  useLayoutEffect(() => {
    setExpanded(false);
  }, [text]);

  useLayoutEffect(() => {
    if (expanded) return undefined;
    const measure = () => {
      const el = textRef.current;
      if (el) setClampable(el.scrollHeight > el.clientHeight + 1);
    };
    measure();
    window.addEventListener("resize", measure);
    return () => window.removeEventListener("resize", measure);
  }, [text, expanded]);

  return (
    <>
      <p ref={textRef} className={expanded ? undefined : styles.reasonClamp}>{text}</p>
      {(clampable || expanded) && (
        <button type="button" className={styles.reasonToggle} onClick={() => setExpanded((value) => !value)}>
          {expanded ? t("RequestReviewPage.showLess") : t("RequestReviewPage.showMore")}
        </button>
      )}
    </>
  );
}

function shortTime(value, t) {
  return formatShortDateTime(value, t("RequestReviewPage.notSet"));
}

function formatRange(startAt, endAt, t) {
  if (!startAt && !endAt) return t("RequestReviewPage.notSet");
  if (!endAt) return t("RequestReviewPage.startingFrom", { time: shortTime(startAt, t) });
  return `${shortTime(startAt, t)} - ${shortTime(endAt, t)}`;
}

function vmSpecLabel(request, t) {
  if (!request) return "-";
  const disk =
    request.resource_type === "vm"
      ? t("RequestReviewPage.diskLabel", { size: request.disk_size ?? 0 })
      : t("RequestReviewPage.rootfsLabel", { size: request.rootfs_size ?? 0 });
  return t("RequestReviewPage.specVm", {
    cores: request.cores,
    memory: (request.memory / 1024).toFixed(1),
    disk,
  });
}

const CHANGE_TYPE_KEYS = {
  cpu: "RequestReviewPage.changeTypeCpu",
  memory: "RequestReviewPage.changeTypeMemory",
  disk: "RequestReviewPage.changeTypeDisk",
  combined: "RequestReviewPage.changeTypeCombined",
  expiry: "RequestReviewPage.changeTypeExpiry",
  gpu: "RequestReviewPage.changeTypeGpu",
};

/** 規格調整的類型：後端的 enum 值換成三語標籤，沒見過的值照原樣顯示 */
export function changeTypeLabel(type, t) {
  return CHANGE_TYPE_KEYS[type] ? t(CHANGE_TYPE_KEYS[type]) : type || "-";
}

/* 記憶體跟建立申請的規格一樣以 GB 顯示（後端存 MB） */
const memoryGb = (mb) => (mb == null ? "-" : (mb / 1024).toFixed(1));

/* 顯卡清單的文字（含沒有顯卡時的「無」）和「我的申請」共用，key 在 personal 命名空間；
   這頁的 t 是 resource 命名空間，呼叫時改指 personal */
function gpuListText(gpus, t) {
  return gpuListLabel(gpus, (key, options) => t(key, { ...options, ns: "personal" }));
}

/* 顯卡申請要搬移時寫「目前節點 → 目標節點」；不知道目前節點（駁回、撤銷的回應）寫「→ 目標節點」，
   只寫節點名稱會被讀成機器現在就在那裡 */
function gpuNodeText(request) {
  const target = gpuMoveTargetNode(request);
  if (!target) return null;
  return request.current_node ? `${request.current_node} → ${target}` : `→ ${target}`;
}

export function specChangeLabel(request, t) {
  const parts = [
    request.requested_cpu
      ? t("RequestReviewPage.specChangeCpu", { from: request.current_cpu ?? "-", to: request.requested_cpu })
      : "",
    request.requested_memory
      ? t("RequestReviewPage.specChangeRam", { from: memoryGb(request.current_memory), to: memoryGb(request.requested_memory) })
      : "",
    request.requested_disk
      ? t("RequestReviewPage.specChangeDisk", { from: request.current_disk ?? "-", to: request.requested_disk })
      : "",
    /* 延期申請二選一：延到某一天，或改成無期限（requested_no_expiry，沒有日期） */
    request.requested_expiry_date || request.requested_no_expiry
      ? t("RequestReviewPage.specChangeExpiry", {
          from: request.current_expiry_date ?? t("RequestReviewPage.expiryUnlimited"),
          to: request.requested_no_expiry
            ? t("RequestReviewPage.expiryUnlimited")
            : request.requested_expiry_date,
        })
      : "",
    /* 顯卡申請（可能多張、可能拔光）：目前的 → 申請的 */
    request.change_type === "gpu"
      ? t("RequestReviewPage.specChangeGpu", {
          from: gpuListText(request.current_gpus, t),
          to: gpuListText(request.requested_gpus, t),
        })
      : "",
  ].filter(Boolean);
  return parts.join(" / ") || changeTypeLabel(request.change_type, t);
}

/* AI API 金鑰申請有專屬的 /ai-api-review 頁；刪除申請是自動處理的佇列
   （無審核動作），由背景任務頁呈現，這裡都不列出 */
function sourceLabel(source, t) {
  return source === "spec" ? t("RequestReviewPage.sourceSpec") : t("RequestReviewPage.sourceCreate");
}

function sourceIcon(item) {
  if (item.source === "spec") return "tune";
  return item.raw?.resource_type === "vm" ? "computer" : "terminal";
}

/* 建立申請的 GPU 欄：有選 vGPU profile 時一併顯示，審核者才分得出同一個
   mapping 下不同規格的申請（後端只回傳 mapping id 與 profile id） */
export function vmRequestGpuText(request, t) {
  if (!request?.gpu_mapping_id) return t("RequestReviewPage.gpuNotRequested");
  return request.gpu_mdev_profile
    ? `${request.gpu_mapping_id} · ${request.gpu_mdev_profile}`
    : request.gpu_mapping_id;
}

/* 審核頁只反映申請本身的狀態；機器後來被刪掉是資源的事，不在這裡呈現 */
function normalizeVmRequest(request, t) {
  const reviewStatus = ["pending", "approved", "rejected", "expired"].includes(request.status)
    ? request.status
    : "other";

  return {
    id: `vm:${request.id}`,
    rawId: request.id,
    source: "vm",
    raw: request,
    reviewStatus,
    status: request.status,
    title: request.hostname || request.name || t("RequestReviewPage.unnamedRequest"),
    user: request.user_full_name || request.user_email || t("RequestReviewPage.unknownUser"),
    userSubtext: request.user_email || request.user_id || "-",
    directText: null,
    timeText: formatRange(request.start_at, request.end_at, t),
    specText: vmSpecLabel(request, t),
    reason: request.reason,
    paramLabel: t("RequestReviewPage.paramLabelOs"),
    paramText:
      request.os_info ||
      request.ostemplate ||
      (request.template_id ? `Template #${request.template_id}` : t("RequestReviewPage.notSet")),
    gpuText: vmRequestGpuText(request, t),
    nodeText: request.assigned_node || request.desired_node || t("RequestReviewPage.nodeNotEvaluated"),
    createdAt: request.created_at,
    reviewedAt: request.reviewed_at,
  };
}

/** 清單標題：延長到期日雖然走規格調整的申請單，標題要寫「延長到期日」（或「改成無期限」），
    審核的人才不用點進去看變更類型 */
export function specRequestTitle(request, t) {
  /* [沒有機器名稱時的 key, 有名稱時的 key]；key 寫成完整字串才搜得到 */
  let keys = ["RequestReviewPage.specChangeTitle", "RequestReviewPage.specChangeTitleNamed"];
  if (request.change_type === "expiry") {
    keys = request.requested_no_expiry
      ? ["RequestReviewPage.noExpiryChangeTitle", "RequestReviewPage.noExpiryChangeTitleNamed"]
      : ["RequestReviewPage.expiryChangeTitle", "RequestReviewPage.expiryChangeTitleNamed"];
  }
  if (request.resource_name) {
    return t(keys[1], { name: request.resource_name, vmid: request.vmid });
  }
  return t(keys[0], { vmid: request.vmid });
}

/* 規格調整／延期審核帶核准者的時區：核准延期時，申請的日期以他當地的那一天計 */
function reviewSpecChange(requestId, body) {
  return SpecChangeRequestsService.review(requestId, { ...body, timezone: browserTimeZone() });
}

export function normalizeSpecRequest(request, t) {
  const isGpu = request.change_type === "gpu";
  /* 管理員直接調整的單：申請人照舊是機器擁有者，這一句另外寫是哪位管理員做的
     （清單列接在申請人後面，詳情放在理由框）；不是直接調整的單為 null */
  const directText = isDirectSpecRequest(request)
    ? t("RequestReviewPage.directByAdmin", {
        name: request.reviewer_name || t("RequestReviewPage.unknownUser"),
      })
    : null;
  return {
    id: `spec:${request.id}`,
    rawId: request.id,
    source: "spec",
    raw: request,
    reviewStatus: request.status,
    status: request.status,
    progressText: specProgressLabel(request, t),
    title: specRequestTitle(request, t),
    user: request.user_full_name || request.user_email || t("RequestReviewPage.unknownUser"),
    userSubtext: request.user_email || request.user_id || "-",
    directText,
    timeText: shortTime(request.created_at, t),
    specText: specChangeLabel(request, t),
    /* 直接調整的理由是後端固定的英文句子，理由框改寫是哪位管理員做的 */
    reason: directText ?? request.reason,
    paramLabel: t("RequestReviewPage.paramLabelChangeType"),
    paramText: changeTypeLabel(request.change_type, t),
    gpuText: isGpu ? gpuListText(request.requested_gpus, t) : "-",
    nodeText: (isGpu && gpuNodeText(request)) || `VMID ${request.vmid}`,
    createdAt: request.created_at,
    reviewedAt: request.reviewed_at,
    cancelledByName: request.cancelled_by_name ?? null,
    cancelledAt: request.cancelled_at ?? null,
    cancelComment: request.cancel_comment ?? null,
  };
}

/* 後端撤銷時寫入的固定英文系統標記，不是人留的備註：取消者與時間已有
   專欄，備註欄不能再把這些句子原樣顯示在三語介面上 */
const CANCEL_SYSTEM_MARKERS = Object.freeze([
  "Cancelled by requester",
  "Cancelled by admin",
  "Cancelled by quick-practice reclaim",
  "Cancelled: resource ownership transferred",
  "Cancelled because the account was deleted",
]);

/* 管理員直接改到期日時寫入的固定標記：改寫成翻譯文字顯示 */
const SUPERSEDED_CANCEL_MARKER = "Superseded: an admin changed the expiry directly";

export function cancellationNote(request, t) {
  const comment = request?.cancel_comment;
  if (
    !comment
    || CANCEL_SYSTEM_MARKERS.includes(comment)
    || CONSUMED_REQUEST_MARKERS.includes(comment)
  ) return null;
  if (comment === SUPERSEDED_CANCEL_MARKER) return t("RequestReviewPage.cancelCommentSuperseded");
  return comment;
}

/* 建立申請被取消時，後端只把系統標記寫進 review_comment、把取消時間寫進
   reviewed_at（沒有獨立的取消欄位）：取消區塊依標記寫出三語句子，
   不把標記當成審核備註顯示 */
export function vmCancellationText(request, t) {
  switch (request?.review_comment) {
    case "Cancelled by requester":
      return t("RequestReviewPage.cancelledByRequester");
    case "Cancelled by admin":
      return t("RequestReviewPage.cancelledByAdmin");
    case "Cancelled by quick-practice reclaim":
      return t("RequestReviewPage.cancelledByQuickPractice");
    case "Cancelled because the account was deleted":
      return t("RequestReviewPage.cancelledByAccountDeletion");
    default:
      return null;
  }
}

function StatusBadge({ status }) {
  const statusMeta = useStatusMeta();
  const meta = statusMeta[status] ?? { label: status, tone: "muted" };
  return (
    <span className={`${styles.badge} ${styles[`badge_${meta.tone}`]}`}>
      {meta.label}
    </span>
  );
}

function EmptyState({ onClearSearch }) {
  const { t } = useTranslation("resource");
  return <SharedEmptyState icon="assignment_turned_in" title={t("RequestReviewPage.emptyTitle")}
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

const TAB_KEYS = ["pending", "approved", "rejected", "expired", "all"];
const LIST_LIMIT = 100;
/* 待審分頁是審核工作佇列，不能被截斷：service 超過後端單頁上限時會自動以 skip 分頁補齊 */
const PENDING_LIST_LIMIT = 1000;
const EMPTY_PAGE = { data: [], count: 0 };
const NO_REQUESTS = Object.freeze([]);

function pageCount(res) {
  return res?.count ?? res?.data?.length ?? 0;
}

/* 狀態篩選交給後端：清單上限 100 筆且依建立時間新到舊，前端自己篩
   會讓比最新 100 筆還舊的待審申請永遠看不到。規格調整沒有 expired 狀態，
   傳過去會 422，不送請求直接視為空。非目前分頁只取筆數（limit=1）給角標用。
   每個分頁×每種上限各是一份快取：切分頁時舊分頁晚回來的回應只會寫進它自己的快取，
   不會蓋掉新分頁的清單；背景刷新也只會撞上同一份快取裡最新的那次請求 */
function useTabPages(key, limit, { enabled = true } = {}) {
  const status = key === "all" ? undefined : key;
  const hasSpec = key !== "expired";
  const vmQuery = useAllVmRequestsQuery(status, { limit }, { enabled });
  const specQuery = useAllSpecChangeRequestsQuery({ status, limit }, { enabled: enabled && hasSpec });
  /* 結果物件是存取追蹤的：兩份查詢用到的欄位都先無條件讀出來，短路判斷才不會漏追蹤 */
  const vmPage = vmQuery.data;
  /* 首載失敗看 useLoadError：沒資料時 v5 每次重抓都清掉 error，看 isError 的錯誤會在背景重試時閃回載入中 */
  const vmLoadError = useLoadError(vmQuery).error;
  const specData = specQuery.data;
  const specLoadError = useLoadError(specQuery).error;
  const specPage = hasSpec ? specData : EMPTY_PAGE;
  const noData = vmPage === undefined || specPage === undefined;
  const failure = vmLoadError ?? (hasSpec ? specLoadError : null);
  return {
    vmPage,
    specPage,
    noData,
    /* 只有「還沒有任何資料」時才算錯誤；背景刷新失敗沿用上一筆資料（與原本靜默刷新相同） */
    error: noData && failure ? failure : null,
    count: noData ? undefined : pageCount(vmPage) + pageCount(specPage),
  };
}

export default function RequestReviewPage() {
  const { t } = useTranslation("resource");
  const tabs = useTabs();
  const statusMeta = useStatusMeta();
  const toast = useToast();
  const [activeTab, setActiveTab] = useState("pending");
  const [query, setQuery] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  /* 切換列時詳情欄捲回頂端，避免殘留上一筆的捲動位置 */
  const detailScrollRef = useRef(null);
  useEffect(() => { detailScrollRef.current?.scrollTo({ top: 0 }); }, [selectedId]);
  const [comment, setComment] = useState("");
  const [reviewing, setReviewing] = useState(false);
  const queryClient = useQueryClient();
  const vmCache = useVmRequestCacheUpdater();
  const specCache = useSpecChangeRequestCacheUpdater();

  /* 清單走 TanStack Query：目前分頁抓完整清單（待審 1000 筆、其他 100 筆），其餘分頁只抓筆數；
     背景 30 秒刷新、分頁隱藏時暫停，切回看過的分頁先顯示快取再背景更新 */
  const list = useTabPages(activeTab, activeTab === "pending" ? PENDING_LIST_LIMIT : LIST_LIMIT);
  /* 角標：目前分頁的筆數取自完整清單，那個分頁的筆數查詢先停著（請求數與原本相同）。
     hook 不能放進迴圈，五個分頁逐一寫出來 */
  const pendingCount = useTabPages("pending", 1, { enabled: activeTab !== "pending" });
  const approvedCount = useTabPages("approved", 1, { enabled: activeTab !== "approved" });
  const rejectedCount = useTabPages("rejected", 1, { enabled: activeTab !== "rejected" });
  const expiredCount = useTabPages("expired", 1, { enabled: activeTab !== "expired" });
  const allCount = useTabPages("all", 1, { enabled: activeTab !== "all" });
  const countPages = {
    pending: pendingCount,
    approved: approvedCount,
    rejected: rejectedCount,
    expired: expiredCount,
    all: allCount,
  };
  const tabCounts = Object.fromEntries(TAB_KEYS.map((key) => [
    key,
    (key === activeTab ? list.count : undefined) ?? countPages[key].count,
  ]));
  const loading = list.noData && !list.error;
  const error = list.error ? (list.error.message ?? t("RequestReviewPage.loadRequestsFailed")) : "";
  const listNoData = list.noData;
  const vmPage = list.vmPage;
  const specPage = list.specPage;
  const requests = useMemo(() => {
    if (listNoData) return NO_REQUESTS;
    return [
      ...(vmPage?.data ?? []).map((r) => normalizeVmRequest(r, t)),
      ...(specPage?.data ?? []).map((r) => normalizeSpecRequest(r, t)),
    ].sort(
      (a, b) =>
        new Date(b.createdAt || 0).getTime() - new Date(a.createdAt || 0).getTime(),
    );
  }, [listNoData, vmPage, specPage, t]);

  /* 不 fallback 到第一筆：背景自動刷新或審核後清單變動時，詳情面板悄悄換人
     會讓審核者對沒看過的申請按下核准 */
  const selected = useMemo(
    () => requests.find((request) => request.id === selectedId) ?? null,
    [requests, selectedId],
  );

  /* 目前那筆不在清單裡了（背景刷新、審核後、換分頁）就清空選取，不 fallback 到別筆
     （理由見 selected 上方）；清單還沒有資料時先不動，等新分頁載入完再判斷 */
  useEffect(() => {
    if (listNoData || selectedId == null) return;
    if (!requests.some((item) => item.id === selectedId)) setSelectedId(null);
  }, [listNoData, requests, selectedId]);

  /* 選取換人（含背景刷新讓原本那筆消失）時備註跟著清空，不能帶到別筆申請上 */
  useEffect(() => { setComment(""); }, [selectedId]);

  /* 待審的 VM 申請才查審核脈絡（可行性、預計節點）；選到別筆就換一份快取 */
  const contextEnabled = Boolean(selected?.rawId)
    && selected?.source === "vm"
    && selected?.reviewStatus === "pending";
  const contextQuery = useVmRequestReviewContextQuery(selected?.rawId, { enabled: contextEnabled });
  /* 脈絡的載入／錯誤用 useQueryView：沒資料時 v5 每次重抓都會清掉 error 並改回
     pending，直接看 isError 會在背景重試（切回視窗）時閃成載入中 */
  const contextView = useQueryView(contextQuery);
  const contextData = contextQuery.data;
  const context = contextEnabled ? (contextData ?? null) : null;
  const contextLoading = contextEnabled && contextView.loading;
  const contextError = contextEnabled && contextView.error
    ? (contextView.error.message ?? t("RequestReviewPage.loadContextFailed"))
    : "";
  const retryContext = contextView.retry;
  const contextFetching = contextQuery.isFetching;
  /* 核准只看最新的脈絡：換回看過的申請時先顯示快取，但重抓完之前不能按核准 */
  const contextBusy = contextEnabled && contextFetching;

  /** 審核、批量拒絕、重試：所有分頁的清單與角標都重抓（有資料時畫面沿用不閃載入畫面），
      審核脈絡也一併失效——別筆申請的核准評估要看最新的容量；還在路上的背景刷新
      會被取消，審核前送出的舊快照不會蓋回來 */
  function refreshAll() {
    return Promise.all([
      vmCache.invalidateEveryone(),
      specCache.invalidateEveryone(),
      queryClient.invalidateQueries({ queryKey: ["vmRequests", "reviewContext"] }),
    ]);
  }

  function changeTab(tab) {
    setActiveTab(tab);
    setComment("");
    setBatchErrors({});
  }

  async function submitReview(status) {
    if (!selected?.rawId || reviewing || batchProgress || selected.reviewStatus !== "pending") return;
    const reviewedId = selected.id;
    setReviewing(true);
    try {
      const body = {
        status,
        review_comment: comment.trim() || null,
      };
      if (selected.source === "vm") {
        await VmRequestsService.review(selected.rawId, body);
      } else {
        await reviewSpecChange(selected.rawId, body);
      }
      toast.success(status === "approved" ? t("RequestReviewPage.approvedToast") : t("RequestReviewPage.rejectedToast"));
      /* 單筆審核成功後，這筆不再是批量失敗的對象：清掉列上殘留的失敗標記 */
      setBatchErrors((current) => {
        if (!(reviewedId in current)) return current;
        const next = { ...current };
        delete next[reviewedId];
        return next;
      });
      /* 只清剛審核的那一筆：送出期間管理員可能已點開別筆，完成後不能把新的選取清掉；
         換選取時 effect 會清備註，留在這裡清會把新選取的備註一併清掉 */
      setSelectedId((current) => (current === reviewedId ? null : current));
      /* 重抓完才解除 reviewing：剛審過的那筆在清單更新前還看得到，期間不能再按一次 */
      await refreshAll();
    } catch (err) {
      toast.error(err?.message ?? t("RequestReviewPage.reviewFailed"));
      /* 失敗也要重抓清單與脈絡：後端狀態可能已變（例如別人剛審過），不能沿用送出前的評估 */
      await refreshAll();
    } finally {
      setReviewing(false);
    }
  }

  const isPending = selected?.reviewStatus === "pending";
  /* 規格調整：機器已刪除（resource_vmid 已清空）就不能核准，後端也會擋 */
  const specResourceGone =
    selected?.source === "spec" && selected?.raw?.resource_exists === false;
  /* 建立申請的「核准」不能按時，原因寫在按鈕旁：評估放不下用後端回的摘要與原因
     （後端已依語系寫好），評估讀不到則說明是讀取失敗（錯誤本身顯示在詳情裡） */
  let approveBlock = null;
  if (isPending && selected?.source === "vm") {
    if (context && !context.feasible) {
      approveBlock = { summary: context.summary, reasons: context.reasons ?? [] };
    } else if (contextError) {
      approveBlock = { summary: t("RequestReviewPage.approveBlockedByContextError"), reasons: [] };
    }
  }
  /* 系統寫入的標記（刪除標記、撤銷標記）不是審核人留的備註，不顯示；已取消的
     申請沒有審核過程（reviewed_at 是取消時間），不把 review_comment 當成審核備註 */
  const rawReviewComment = selected?.raw?.review_comment;
  const reviewNote =
    selected?.status !== "cancelled"
    && rawReviewComment
    && rawReviewComment !== selected?.raw?.cancel_comment
    && !CONSUMED_REQUEST_MARKERS.includes(rawReviewComment)
    && !CANCEL_SYSTEM_MARKERS.includes(rawReviewComment)
    && rawReviewComment !== SUPERSEDED_CANCEL_MARKER
      ? rawReviewComment
      : null;
  const vmCancellation = selected?.source === "vm" && selected?.status === "cancelled"
    ? vmCancellationText(selected.raw, t)
    : null;
  /* 已取消的建立申請只要有取消文字或取消時間就顯示取消區塊：標記對不上
     已知清單時內容退回「未填寫備註」，時間照樣顯示，不能整個區塊消失 */
  const showVmCancellation = selected?.source === "vm"
    && selected?.status === "cancelled"
    && Boolean(vmCancellation || selected.reviewedAt);

  const visibleRequests = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return requests;
    return requests.filter((request) => {
      const searchable = [
        sourceLabel(request.source, t),
        request.title,
        request.user,
        request.userSubtext,
        request.directText,
        /* 比對畫面上顯示的狀態文字（跟徽章同一份），不是後端的英文代碼 */
        statusMeta[request.status]?.label ?? request.status,
        request.progressText,
        request.specText,
        request.timeText,
        request.gpuText,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return searchable.includes(q);
    });
  }, [query, requests, statusMeta, t]);

  /* 批量核准／拒絕：只勾得到看得見的待審申請；換分頁、搜尋或刷新後看不到的自動取消勾選 */
  const selectableIds = visibleRequests
    .filter((request) => request.reviewStatus === "pending")
    .map((request) => request.id);
  const selection = useRowSelection(selectableIds);
  const selectedRequests = visibleRequests.filter((request) => selection.isSelected(request.id));
  /* 規格調整的機器已刪除就不能核准（同單筆）：批量核准略過這幾筆，拒絕不受影響 */
  const approvableRequests = selectedRequests.filter((request) => (
    !(request.source === "spec" && request.raw?.resource_exists === false)
  ));
  /* 對話框關閉動畫期間還要知道是哪一種，所以動作與開關分開記 */
  const [batchAction, setBatchAction] = useState("rejected");
  const [batchOpen, setBatchOpen] = useState(false);
  const batchDialog = useDialogPresence(batchOpen);
  const [batchProgress, setBatchProgress] = useState(null); // { action, done, total }
  /* 上一次批量沒成功的那幾筆：原因標在各自的列上（id → { action, reason }），下一次批量或換分頁時清掉 */
  const [batchErrors, setBatchErrors] = useState({});
  /* 核准照申請時間先後送（清單是新到舊）：資源不夠時被擠掉的是後申請的，不是先申請的 */
  const batchTargets = batchAction === "approved"
    ? [...approvableRequests].sort((a, b) => new Date(a.createdAt || 0).getTime() - new Date(b.createdAt || 0).getTime())
    : selectedRequests;

  function openBatchDialog(action) {
    setBatchAction(action);
    setBatchOpen(true);
  }

  async function batchReview(reviewComment) {
    const action = batchAction;
    const targets = batchTargets;
    /* 單筆審核送出中不能開批量，兩邊會重複處理同一筆 */
    if (!targets.length || batchProgress || reviewing) return;
    setBatchOpen(false);
    const approving = action === "approved";
    setBatchErrors({});
    setBatchProgress({ action, done: 0, total: targets.length });
    const body = { status: action, review_comment: reviewComment };
    const res = await runBatch(
      targets,
      (item) => (item.source === "vm"
        ? VmRequestsService.review(item.rawId, body)
        : reviewSpecChange(item.rawId, body)),
      {
        /* 核准會由後端挑節點並預留資源：一筆一筆送，後面的才看得到前面剛預留的量 */
        concurrency: approving ? 1 : 3,
        onProgress: ({ done, total }) => setBatchProgress({ action, done, total }),
      },
    );
    const failed = res.results.filter((r) => !r.ok);
    if (failed.length === 0) {
      toast.success(t(approving ? "RequestReviewPage.batchApprovedToast" : "RequestReviewPage.batchRejectedToast", { count: res.succeeded }));
    } else {
      toast.error(t(approving ? "RequestReviewPage.batchApproveFailedKeptToast" : "RequestReviewPage.batchRejectFailedKeptToast", { succeeded: res.succeeded, failed: res.failed }));
    }
    /* 失敗的原因（資源不足、時段已過…）標在各自的列上，不用一筆筆點開猜 */
    setBatchErrors(Object.fromEntries(failed.map((r) => [
      r.item.id,
      { action, reason: r.error?.message ?? t("RequestReviewPage.reviewFailed") },
    ])));
    /* 成功的取消勾選，失敗的留著可以直接再試；靜默刷新，清單不閃載入畫面 */
    selection.replace(failed.map((r) => r.item.id));
    setBatchProgress(null);
    await refreshAll();
  }

  const approveSkipped = selectedRequests.length - approvableRequests.length;
  const approveHint = approvableRequests.length === 0
    ? t("RequestReviewPage.batchApproveNotApplicable")
    : approveSkipped > 0
      ? t("RequestReviewPage.batchApproveApplicableHint", { count: approvableRequests.length, skipped: approveSkipped })
      : undefined;

  return (
    <div className={styles.page}>
      <PageHeader title={t("RequestReviewPage.pageTitle")} />

      {/* 平常是分頁切換＋搜尋；勾選待審申請後原地換成批量核准／拒絕（同一個高度，清單不會跳） */}
      <DataToolbar
        selecting={selectedRequests.length > 0 || Boolean(batchProgress)}
        batch={(
          <BatchBar
            countLabel={t("RequestReviewPage.selectedCount", { count: selectedRequests.length })}
            onClear={selection.clear}
            selectAll={{
              checked: selection.allSelected,
              indeterminate: selection.someSelected,
              onToggle: selection.toggleAll,
            }}
            progress={batchProgress && {
              text: t(batchProgress.action === "approved" ? "RequestReviewPage.batchApproving" : "RequestReviewPage.batchRejecting", batchProgress),
              done: batchProgress.done,
              total: batchProgress.total,
            }}
          >
            <BatchAction
              icon="check"
              label={t("RequestReviewPage.approve")}
              disabled={approvableRequests.length === 0 || reviewing}
              title={approveHint}
              onClick={() => openBatchDialog("approved")}
            />
            <BatchDivider />
            <BatchAction
              icon="block"
              label={t("RequestReviewPage.reject")}
              danger
              disabled={reviewing}
              onClick={() => openBatchDialog("rejected")}
            />
          </BatchBar>
        )}
      >
        <SegmentedControl
          className={styles.tabsControl}
          options={tabs.map(({ key, label }) => ({
            value: key,
            label,
            badge: tabCounts[key] ?? 0,
            buttonProps: key === "pending" ? { "data-guide-tab": "request-review-pending" } : undefined,
          }))}
          value={activeTab}
          onChange={changeTab}
          ariaLabel={t("RequestReviewPage.tabsAriaLabel")}
        />
        <ToolbarSearch
          value={query}
          onChange={setQuery}
          placeholder={t("RequestReviewPage.searchPlaceholder")}
        />
      </DataToolbar>

      <div className={styles.content}>
        <div className={styles.reviewGrid}>
          <section className={styles.listPane} data-guide="request-review-list">
            {loading ? (
              <LoadingState text={t("RequestReviewPage.loadingRequests")} />
            ) : error ? (
              <div className={styles.stateBox}>
                <span>{error}</span>
                <button type="button" className={styles.btnSecondary} onClick={() => refreshAll()}>
                  {t("RequestReviewPage.retry")}
                </button>
              </div>
            ) : visibleRequests.length === 0 ? (
              <EmptyState onClearSearch={query.trim() ? () => setQuery("") : undefined} />
            ) : (
              <div className={styles.list}>
                {visibleRequests.map((request) => (
                  /* 勾選框跟開詳情的按鈕並排（按鈕裡不能放勾選框）；「全部」分頁已審過的那幾列留空格對齊 */
                  <div
                    key={request.id}
                    className={`${styles.row} ${selected?.id === request.id ? styles.rowActive : ""} ${selection.isSelected(request.id) ? styles.rowSelected : ""}`}
                  >
                    {selectableIds.length > 0 && (
                      <div className={styles.rowCheck} data-guide="request-review-row-select">
                        {request.reviewStatus === "pending" && (
                          <SelectCheckbox
                            checked={selection.isSelected(request.id)}
                            disabled={Boolean(batchProgress)}
                            onToggle={(shiftKey) => selection.toggle(request.id, shiftKey)}
                            ariaLabel={t("RequestReviewPage.selectRowAria", { name: request.title })}
                          />
                        )}
                      </div>
                    )}
                    {/* 勾選狀態下點待審的列改成勾選，不開詳情；已審過的列照舊開詳情 */}
                    <button
                      type="button"
                      className={styles.rowButton}
                      data-guide="request-review-row"
                      onClick={(event) => {
                        /* 批量進行中不改勾選：送出的對象已固定，取消勾選不會排除那一筆 */
                        if (!batchProgress && selection.rowClick(request.id, event)) return;
                        setSelectedId(request.id);
                      }}
                    >
                      <div className={styles.rowIcon}>
                        <MIcon name={sourceIcon(request)} size={20} />
                      </div>
                      <div className={styles.rowMain}>
                        <span className={styles.rowName}>{request.title}</span>
                        <span className={styles.rowMeta}>
                          {sourceLabel(request.source, t)}・{request.user}
                          {request.directText && `・${request.directText}`}
                        </span>
                        {applicantSubtext(request) && (
                          <span className={styles.rowEmail} title={applicantSubtext(request)}>
                            {applicantSubtext(request)}
                          </span>
                        )}
                        {request.reviewStatus === "pending" && batchErrors[request.id] && (
                          <span className={styles.rowError}>
                            <MIcon name="error_outline" size={14} />
                            <span>
                              {t("RequestReviewPage.batchFailedReason", {
                                action: t(batchErrors[request.id].action === "approved" ? "RequestReviewPage.approve" : "RequestReviewPage.reject"),
                                reason: batchErrors[request.id].reason,
                              })}
                            </span>
                          </span>
                        )}
                      </div>
                      <div className={styles.rowSide}>
                        <StatusBadge status={request.status} />
                        {request.progressText && <span className={styles.rowProgress}>{request.progressText}</span>}
                        <span className={styles.rowTime}>{request.timeText}</span>
                      </div>
                    </button>
                  </div>
                ))}
              </div>
            )}
          </section>

          <section className={styles.detailPane} data-guide="request-review-detail">
            {!selected ? (
              <div className={styles.stateBox}>{t("RequestReviewPage.selectARequest")}</div>
            ) : (
              <>
                <div className={styles.detailScroll} ref={detailScrollRef}>
                  <div className={styles.detailHeader}>
                    <h2>{selected.title}</h2>
                    <p>{selected.user}</p>
                    {applicantSubtext(selected) && <p>{applicantSubtext(selected)}</p>}
                  </div>
  
                  <div className={styles.infoGrid}>
                    <InfoRow label={t("RequestReviewPage.infoLabelType")} value={sourceLabel(selected.source, t)} />
                    <InfoRow label={t("RequestReviewPage.infoLabelSpec")} value={selected.specText} />
                    <InfoRow label={t("RequestReviewPage.infoLabelTime")} value={selected.timeText} />
                    <InfoRow label={selected.paramLabel} value={selected.paramText} />
                    <InfoRow label={t("RequestReviewPage.infoLabelGpu")} value={selected.gpuText} />
                    <InfoRow label={t("RequestReviewPage.infoLabelNode")} value={context?.projected_node || selected.nodeText} />
                  </div>
  
                  <div className={styles.reasonBox}>
                    <span>{t("RequestReviewPage.reasonLabel")}</span>
                    <ExpandableText text={selected.reason} />
                  </div>
  
                  {contextLoading && <LoadingState text={t("RequestReviewPage.loadingContext")} />}
                  {contextError && selected.source === "vm" && (
                    <div className={`${styles.stateBox} ${styles.stateError}`}>
                      <span>{contextError}</span>
                      <button type="button" className={styles.btnSecondary} onClick={() => retryContext()}>
                        {t("RequestReviewPage.retry")}
                      </button>
                    </div>
                  )}
                  {!isPending && (
                    <>
                      {/* 管理員直接調整的單沒有審核過程（reviewed_at 是建單時間），已取消的
                          申請也沒有（reviewed_at 是取消時間），都不顯示審核備註那一塊 */}
                      {!selected.directText && selected.status !== "cancelled" && (reviewNote || selected.reviewedAt) && (
                        <div className={styles.reasonBox}>
                          <span>
                            {t("RequestReviewPage.commentLabel")}
                            {selected.reviewedAt ? t("RequestReviewPage.reviewedAtSuffix", { time: shortTime(selected.reviewedAt, t) }) : ""}
                          </span>
                          <ExpandableText text={reviewNote || t("RequestReviewPage.noReviewNote")} />
                        </div>
                      )}
                      {selected.source === "spec" && selected.status === "cancelled" && (
                        (selected.cancelledByName || selected.cancelledAt || cancellationNote(selected.raw, t)) && (
                          <div className={styles.reasonBox}>
                            <span>
                              {t("RequestReviewPage.cancellationLabel")}
                              {selected.cancelledAt ? t("RequestReviewPage.cancelledAtSuffix", { time: shortTime(selected.cancelledAt, t) }) : ""}
                            </span>
                            <ExpandableText text={[
                              selected.cancelledByName
                                ? t("RequestReviewPage.cancelledBy", { name: selected.cancelledByName })
                                : "",
                              cancellationNote(selected.raw, t),
                            ].filter(Boolean).join(" / ") || t("RequestReviewPage.noReviewNote")} />
                          </div>
                        )
                      )}
                      {showVmCancellation && (
                        <div className={styles.reasonBox}>
                          <span>
                            {t("RequestReviewPage.cancellationLabel")}
                            {selected.reviewedAt ? t("RequestReviewPage.cancelledAtSuffix", { time: shortTime(selected.reviewedAt, t) }) : ""}
                          </span>
                          <ExpandableText text={vmCancellation || t("RequestReviewPage.noReviewNote")} />
                        </div>
                      )}
                      {selected.source === "spec" && selected.raw?.status === "approved" && (
                        <div className={styles.reasonBox}>
                          <span>
                            {t("RequestReviewPage.applyResultLabel")}
                            {selected.raw.applied_at ? t("RequestReviewPage.applyResultAppliedAt", { time: shortTime(selected.raw.applied_at, t) }) : ""}
                          </span>
                          <p>
                            {selected.raw.apply_error
                              || (selected.raw.apply_status === "applied"
                                ? t("RequestReviewPage.applyResultApplied")
                                : selected.raw.apply_status === "applying"
                                  ? t("RequestReviewPage.applyResultApplying")
                                  : selected.raw.apply_status === "interrupted"
                                    ? t("RequestReviewPage.applyResultInterrupted")
                                    : t("RequestReviewPage.applyResultAwaiting"))}
                          </p>
                        </div>
                      )}
                    </>
                  )}
                </div>

                {isPending && (
                  <div className={styles.reviewBar} data-guide="request-review-decision">
                    {specResourceGone && (
                      <div className={styles.goneHint}>
                        <span className={styles.doneText}>
                          {t("RequestReviewPage.specResourceGoneHint")}
                        </span>
                      </div>
                    )}
                    {approveBlock && (
                      <div className={styles.blockedHint} role="status">
                        <MIcon name="warning" size={16} />
                        <div>
                          <strong>{approveBlock.summary}</strong>
                          {approveBlock.reasons.length > 0 && (
                            <ul>
                              {approveBlock.reasons.map((reason) => <li key={reason}>{reason}</li>)}
                            </ul>
                          )}
                        </div>
                      </div>
                    )}
                    <label className={styles.commentField}>
                      <span>{t("RequestReviewPage.commentLabel")}</span>
                      <textarea
                        value={comment}
                        onChange={(event) => setComment(event.target.value)}
                        disabled={reviewing}
                        placeholder={t("RequestReviewPage.commentPlaceholder")}
                      />
                    </label>
                    <div className={styles.rowActions}>
                      <button
                        type="button"
                        className={styles.btnApprove}
                        disabled={reviewing || batchProgress || (selected.source === "vm" && (contextBusy || !context?.feasible)) || specResourceGone}
                        onClick={() => submitReview("approved")}
                      >
                        {t("RequestReviewPage.approve")}
                      </button>
                      <button
                        type="button"
                        className={styles.btnReject}
                        disabled={reviewing || batchProgress}
                        onClick={() => submitReview("rejected")}
                      >
                        {t("RequestReviewPage.reject")}
                      </button>
                    </div>
                  </div>
                )}
              </>
            )}
          </section>
        </div>
      </div>

      {batchDialog.open && (
        <BatchReviewDialog
          tone={batchAction === "approved" ? "approve" : "reject"}
          title={t(batchAction === "approved" ? "RequestReviewPage.batchApproveTitle" : "RequestReviewPage.batchRejectTitle", { count: batchTargets.length })}
          description={t(batchAction === "approved" ? "RequestReviewPage.batchApproveDesc" : "RequestReviewPage.batchRejectDesc")}
          items={batchTargets.map((item) => ({
            id: item.id,
            icon: sourceIcon(item),
            name: item.title,
            sub: applicantSubtext(item) ? `${item.user} · ${applicantSubtext(item)}` : item.user,
          }))}
          moreLabel={(count) => t("RequestReviewPage.batchNamesMore", { count })}
          commentLabel={t("RequestReviewPage.commentLabel")}
          commentPlaceholder={t("RequestReviewPage.batchCommentPlaceholder")}
          confirmLabel={t(batchAction === "approved" ? "RequestReviewPage.batchApproveConfirm" : "RequestReviewPage.batchRejectConfirm", { count: batchTargets.length })}
          cancelLabel={t("RequestReviewPage.cancel")}
          closing={batchDialog.closing}
          onClose={() => setBatchOpen(false)}
          onSubmit={batchReview}
        />
      )}
    </div>
  );
}
