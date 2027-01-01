import { useEffect, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./RecycleBinPage.module.scss";
import PageHeader from "../../../components/PageHeader/PageHeader";
import DataTable from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import DataToolbar from "../../../components/DataToolbar/DataToolbar";
import BatchBar, { BatchAction, BatchDivider } from "../../../components/DataToolbar/BatchBar";
import SelectCheckbox from "../../../components/DataToolbar/SelectCheckbox";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import Pagination from "../../../components/Pagination/Pagination";
import MIcon from "../../../components/MIcon";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import StatusBadge from "../../../components/StatusBadge/StatusBadge";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import ErrorState from "../../../components/ErrorState/ErrorState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { RecycleBinService } from "../../../services/recycleBin";
import { isNotFound } from "../../../services/api";
import { useRecycleBinCacheUpdater, useRecycleBinQuery } from "../../../queries/recycleBin";
import { useLoadFailureMessage, useQueryView } from "../../../hooks/useQueryLoadState";
import useRowSelection from "../../../hooks/useRowSelection";
import useTableFit from "../../../hooks/useTableFit";
import { useRestoreNoticeToast } from "../../../hooks/useRestoreNoticeToast";
import { useToast } from "../../../hooks/useToast";
import BreakAtSign from "../../../components/BreakAtSign/BreakAtSign";
import { formatDate, formatDateTime } from "../../../utils/formatDate";
import { joinList } from "../../../utils/joinList";
import { runBatch } from "../../../utils/runBatch";

/* 後端還沒回來時先用的保留天數（後端固定 30 天，以 API 的 retention_days 為準） */
const DEFAULT_RETENTION_DAYS = 30;
/* 剩這幾天以內（含不到一天）用警示色 */
const WARN_DAYS = 3;
const DAY_MS = 24 * 60 * 60 * 1000;
/* 批量永久刪除的確認框最多列出幾筆名稱，其餘寫「等 N 筆」 */
const BATCH_NAME_PREVIEW = 5;
/* 一頁幾筆：管理員看得到所有人刪的東西，量大時分頁（跟使用者管理、稽核日誌一樣 50 筆） */
const PAGE_SIZE = 50;
const EMPTY = Object.freeze([]);
/* 會被上層連帶永久刪除的附屬種類：上層先送出時它們在後端一併消失，
   後續送出時回 404 只代表「已不在回收桶裡」、目標已達成，不算失敗。
   其他種類的 404 不代表已刪：例如備份的 PVE 連線斷線、或機器已不在 PVE，
   後端也會回 404 但項目仍留在回收桶，所以一律算失敗並顯示原因 */
const CASCADE_PURGED_KINDS = new Set(["course_environment_file", "judge_script", "template_attachment"]);

/** 來源（被刪的東西原本在哪個功能）：下拉選單的順序照這裡 */
const KIND_ORDER = Object.freeze([
  "resource",
  "template",
  "template_attachment",
  "backup",
  "course_environment",
  "course_environment_file",
  "class_week_file",
  "user_group",
  "user",
  "feedback",
  "judge_session",
  "judge_script",
]);

/** 列的 key：kind 不同的兩筆 id 可能一樣（例如兩種 UUID 表），所以一律帶 kind */
function itemKey(item) {
  return `${item.kind}:${item.id}`;
}

/**
 * 距離自動永久刪除還有幾天：只算完整的天數（剩 29 天又 23 小時算 29 天），不把期限說得比實際長。
 * 不到一天回 0；日期讀不懂回 null。
 */
function remainingDays(expiresAt, now) {
  const ms = new Date(expiresAt).getTime() - now;
  if (!Number.isFinite(ms)) return null;
  return Math.max(0, Math.floor(ms / DAY_MS));
}

function kindLabel(t, kind) {
  return t(`RecycleBinPage.kind.${kind}`, { defaultValue: kind });
}

function deleterName(item) {
  return item.trashed_by_name || item.trashed_by_email || "—";
}

/* 搜尋比對：名稱、補充說明（VMID、所屬範本…）；管理員另外比對刪除者的姓名與信箱 */
function matchesQuery(item, needle, withDeleter) {
  if (!needle) return true;
  const fields = [item.name, item.detail];
  if (withDeleter) fields.push(item.trashed_by_name, item.trashed_by_email);
  return fields.some((field) => String(field ?? "").toLowerCase().includes(needle));
}

/* ── 窄版收欄（useTableFit，樣式規範「表格」規則四） ──
   依序收起刪除時間、刪除者、來源；勾選、名稱、剩餘、操作永遠在。
   來源徽章與刪除者收進名稱底下（這一筆是什麼、誰刪的），刪除時間收進剩餘底下（時間放一起）。
   欄寬只寫在這裡：完整日期時間（2026/12/08 14:20:00）要 170px；操作欄靠右，兩顆 32px 列按鈕加左 16＋右 24px 內距，
   中文排得下一列，日文、英文（Restore／Delete forever）在 180px 會換成上下兩顆。
   名稱欄 grow：表格比欄寬合計寬時多出來的寬度全給名稱（長主機名稱、檔名少折幾行），其他欄固定。
   管理員多刪除者一欄，全部 1088px：1366 筆電（約 944px）收掉刪除時間剩 918px；
   1440 開著 AI 助手（約 567px）收到只剩勾選、名稱、剩餘、操作 538px 也放得下。
   手機（約 448px）收到底仍放不下，改成一筆一張卡片：勾選框在左上，第一行名稱＋剩餘天數，
   名稱底下照樣是來源徽章與刪除者、剩餘底下是刪除日期，最底下一行還原／永久刪除 */
const BASE_FIT_COLUMNS = [
  { id: "select", width: 48, select: true },
  { id: "name", width: 190, grow: true },
  { id: "kind", width: 210, fold: 3 },
  { id: "trashed_at", width: 170, fold: 1 },
  { id: "remaining", width: 120 },
  { id: "actions", width: 180 },
];
export const FIT_COLUMNS = Object.freeze(BASE_FIT_COLUMNS);
export const ADMIN_FIT_COLUMNS = Object.freeze([
  ...BASE_FIT_COLUMNS.slice(0, 3),
  { id: "trashed_by", width: 170, fold: 2 },
  ...BASE_FIT_COLUMNS.slice(3),
]);

/* ── 表格欄位（TanStack Table v9）──
   欄位定義放模組層級：v9 的 FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會讓整格重新掛載。
   會變的頁面狀態（勾選、操作中、目前時間）經 table meta 交給各欄，在 cell 的箭頭函式裡讀出來再傳給元件 */
const columnHelper = createColumnHelper();

function HeaderLabel({ column }) {
  const { t } = useTranslation("personal");
  return t(column.columnDef.meta.headerKey);
}

/* 來源是分類、不是狀態：一律中性灰徽章（樣式規範「非狀態的中性標籤用 badge_muted」），不按來源上色 */
function KindBadge({ kind }) {
  const { t } = useTranslation("personal");
  return <StatusBadge tone="muted">{kindLabel(t, kind)}</StatusBadge>;
}

/* 名稱＋補充說明（VMID、所屬範本…）；窄版收起的來源與刪除者畫在底下。
   來源收進來時徽章跟補充說明排同一行（[備份] 專題-後端API），放不下時說明換到徽章下一行 */
function NameCell({ item }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  return (
    <>
      <div className={styles.name}><BreakAtSign text={item.name} /></div>
      {fit.isFolded("kind") ? (
        <div className={styles.metaRow}>
          <KindBadge kind={item.kind} />
          {item.detail && <span className={styles.metaText}>{item.detail}</span>}
        </div>
      ) : item.detail && <div className={styles.subLine}>{item.detail}</div>}
      {fit.isFolded("trashed_by") && (
        <div className={styles.subLine}>
          <Trans t={t} i18nKey="RecycleBinPage.foldedTrashedBy" components={{ name: <BreakAtSign text={deleterName(item)} /> }} />
        </div>
      )}
    </>
  );
}

function TrashedByCell({ item }) {
  const name = deleterName(item);
  /* 有名稱時把信箱放進 title：同名的人分得出來 */
  const title = item.trashed_by_name && item.trashed_by_email ? item.trashed_by_email : undefined;
  return <span className={styles.wrap} title={title}><BreakAtSign text={name} /></span>;
}

function TrashedAtCell({ value }) {
  return formatDateTime(value);
}

/* 剩幾天：3 天以內用警示色；完整的到期時間在 title。窄版收起的刪除時間接在底下；
   卡片不畫刪除日期：剩餘天數就是這一格要看的，右上角只放它，左邊的名稱才有寬度 */
function RemainingCell({ item, now }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const days = remainingDays(item.expires_at, now);
  const label = days == null
    ? "—"
    : days < 1
      ? t("RecycleBinPage.lessThanADay")
      : t("RecycleBinPage.daysLeft", { count: days });
  const warn = days != null && days <= WARN_DAYS;
  return (
    <>
      <span
        className={warn ? styles.remainingWarn : styles.remaining}
        title={days == null ? undefined : t("RecycleBinPage.expiresAtTitle", { time: formatDateTime(item.expires_at) })}
      >
        {label}
      </span>
      {fit.isFolded("trashed_at") && !fit.cards && (
        <div className={styles.subLine} title={formatDateTime(item.trashed_at)}>
          {t("RecycleBinPage.foldedTrashedAt", { date: formatDate(item.trashed_at) })}
        </div>
      )}
    </>
  );
}

function RowActions({ item, busy, onRestore, onPurge }) {
  const { t } = useTranslation("personal");
  return (
    <div className={styles.actions}>
      <button
        type="button"
        className={styles.rowBtn}
        disabled={busy}
        onClick={() => onRestore(item)}
        aria-label={t("RecycleBinPage.restoreAria", { name: item.name })}
      >
        {t("RecycleBinPage.restore")}
      </button>
      <button
        type="button"
        className={styles.rowBtnDanger}
        disabled={busy}
        onClick={() => onPurge(item)}
        aria-label={t("RecycleBinPage.purgeAria", { name: item.name })}
      >
        {t("RecycleBinPage.purge")}
      </button>
    </div>
  );
}

function SelectAllHeader({ checked, indeterminate, disabled, onToggle }) {
  const { t } = useTranslation("personal");
  return (
    <SelectCheckbox
      cell
      checked={checked}
      indeterminate={indeterminate}
      disabled={disabled}
      onToggle={onToggle}
      ariaLabel={t("RecycleBinPage.selectAllAria")}
    />
  );
}

function RowSelectCell({ item, selected, disabled, onToggle }) {
  const { t } = useTranslation("personal");
  return (
    <SelectCheckbox
      cell
      checked={selected}
      disabled={disabled}
      onToggle={(shiftKey) => onToggle(item.key, shiftKey)}
      ariaLabel={t("RecycleBinPage.selectRowAria", { name: item.name })}
    />
  );
}

function columnMeta(headerKey, extra) {
  return { headerKey, thClassName: styles.th, tdClassName: styles.td, ...extra };
}

const selectColumn = columnHelper.display({
  id: "select",
  header: ({ table }) => <SelectAllHeader {...table.options.meta.selectAll} />,
  cell: ({ row, table }) => (
    <RowSelectCell
      item={row.original}
      selected={table.options.meta.isSelected(row.original.key)}
      disabled={table.options.meta.selectionDisabled}
      onToggle={table.options.meta.onToggleSelect}
    />
  ),
  meta: { thClassName: styles.th, tdClassName: styles.td },
});

const nameColumn = columnHelper.display({
  id: "name",
  header: HeaderLabel,
  cell: ({ row }) => <NameCell item={row.original} />,
  meta: columnMeta("RecycleBinPage.colName"),
});

const kindColumn = columnHelper.display({
  id: "kind",
  header: HeaderLabel,
  cell: ({ row }) => <KindBadge kind={row.original.kind} />,
  meta: columnMeta("RecycleBinPage.colSource"),
});

const trashedByColumn = columnHelper.display({
  id: "trashed_by",
  header: HeaderLabel,
  cell: ({ row }) => <TrashedByCell item={row.original} />,
  meta: columnMeta("RecycleBinPage.colTrashedBy"),
});

const tailColumns = [
  columnHelper.display({
    id: "trashed_at",
    header: HeaderLabel,
    cell: ({ row }) => <TrashedAtCell value={row.original.trashed_at} />,
    meta: columnMeta("RecycleBinPage.colTrashedAt"),
  }),
  columnHelper.display({
    id: "remaining",
    header: HeaderLabel,
    cell: ({ row, table }) => <RemainingCell item={row.original} now={table.options.meta.now} />,
    meta: columnMeta("RecycleBinPage.colRemaining"),
  }),
  columnHelper.display({
    id: "actions",
    header: HeaderLabel,
    cell: ({ row, table }) => {
      const meta = table.options.meta;
      return (
        <RowActions
          item={row.original}
          busy={meta.isBusy(row.original.key)}
          onRestore={meta.onRestore}
          onPurge={meta.onPurge}
        />
      );
    },
    meta: columnMeta("RecycleBinPage.colActions", { align: "end" }),
  }),
];

/* 刪除者只有管理員（can_see_all）看得到；欄位順序要跟 FIT_COLUMNS／ADMIN_FIT_COLUMNS 一致 */
const userColumns = columnHelper.columns([selectColumn, nameColumn, kindColumn, ...tailColumns]);
const adminColumns = columnHelper.columns([selectColumn, nameColumn, kindColumn, trashedByColumn, ...tailColumns]);

/* 回應裡的項目加上列的 key；模組層級的函式讓 useQuery 的 select 結果能被快取 */
function selectBin(data) {
  return {
    items: (data?.items ?? EMPTY).map((item) => ({ ...item, key: itemKey(item) })),
    retentionDays: data?.retention_days ?? DEFAULT_RETENTION_DAYS,
    canSeeAll: Boolean(data?.can_see_all),
  };
}

export default function RecycleBinPage() {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const restoreNotice = useRestoreNoticeToast();
  const confirm = useConfirm();
  const binQuery = useRecycleBinQuery({ select: selectBin });
  const binCache = useRecycleBinCacheUpdater();
  const view = useQueryView(binQuery);
  const items = binQuery.data?.items ?? EMPTY;
  const canSeeAll = binQuery.data?.canSeeAll ?? false;
  const retentionDays = binQuery.data?.retentionDays ?? DEFAULT_RETENTION_DAYS;
  /* 剩幾天以這份資料抓回來的時間為準（有列時一定已經抓到過）：背景每 30 秒重抓一次，數字跟著更新 */
  const now = binQuery.dataUpdatedAt;

  /* 同一串讀取失敗只提示一次（背景重抓失敗沿用舊清單） */
  const loadFailed = useLoadFailureMessage(binQuery, t("Error.generic", { ns: "common" }));
  useEffect(() => {
    if (loadFailed) toast.error(loadFailed);
  }, [loadFailed, toast]);

  /* 來源篩選：「全部」＋清單裡出現過的來源（照 KIND_ORDER；後端日後多的來源接在最後）。
     選中的來源被清空了（最後一筆還原或永久刪除）就回到「全部」；只有一種來源時不顯示（篩了也一樣） */
  const [source, setSource] = useState("all");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const counts = new Map();
  items.forEach((item) => counts.set(item.kind, (counts.get(item.kind) ?? 0) + 1));
  const sourceOptions = [
    ...KIND_ORDER.filter((kind) => counts.has(kind)),
    ...[...counts.keys()].filter((kind) => !KIND_ORDER.includes(kind)),
  ];
  const activeSource = source !== "all" && counts.has(source) ? source : "all";
  const needle = query.trim().toLowerCase();
  const shown = items.filter((item) => (activeSource === "all" || item.kind === activeSource)
    && matchesQuery(item, needle, canSeeAll));
  const filtering = activeSource !== "all" || needle !== "";

  /* 分頁：篩選或搜尋一改就回第一頁；還原或刪掉最後一頁的最後幾筆時退回最後一頁 */
  const totalPages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const currentPage = Math.min(page, totalPages - 1);
  const paged = shown.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);

  function changeSource(value) {
    setSource(value);
    setPage(0);
  }

  function changeQuery(value) {
    setQuery(value);
    setPage(0);
  }

  function clearFilters() {
    setSource("all");
    setQuery("");
    setPage(0);
  }

  /* 勾選：只認畫面上看得到的（這一頁）；換來源、搜尋、換頁或重抓後消失的自動取消勾選 */
  const selection = useRowSelection(paged.map((item) => item.key));
  const selectedItems = paged.filter((item) => selection.isSelected(item.key));
  const [batchProgress, setBatchProgress] = useState(null); // { action, done, total }
  const batchRunning = batchProgress != null;
  /* 單筆還原／永久刪除進行中的列（key）：那一列的按鈕先停用 */
  const [pendingKeys, setPendingKeys] = useState(() => new Set());

  function markPending(key, pending) {
    setPendingKeys((prev) => {
      const next = new Set(prev);
      if (pending) next.add(key);
      else next.delete(key);
      return next;
    });
  }

  /* 成功後全站查詢一起失效：還原的東西要在原本的功能頁出現，永久刪除會釋放配額與 IP；
     沒有一筆成功時只重抓回收桶（項目可能已經被別人處理或到期） */
  function refreshAfter(succeeded) {
    return succeeded > 0 ? binCache.invalidateEverything() : binCache.invalidate();
  }

  async function restoreOne(item) {
    if (pendingKeys.has(item.key) || batchProgress) return;
    markPending(item.key, true);
    let succeeded = 0;
    try {
      const restored = await RecycleBinService.restore(item.kind, item.id);
      succeeded = 1;
      /* 還原的機器已到期或快到期：不申請延期會被永久刪除，換成警告講清楚 */
      if (restored?.notice) restoreNotice.showNotice(restored.notice);
      else toast.success(t("RecycleBinPage.restored"));
    } catch (e) {
      toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    }
    await refreshAfter(succeeded);
    markPending(item.key, false);
  }

  async function purgeOne(item) {
    if (pendingKeys.has(item.key) || batchProgress) return;
    /* 機器的永久刪除會動到 PVE（磁碟、IP、備份），講清楚 */
    const ok = await confirm({
      title: t("RecycleBinPage.purgeTitle", { name: item.name }),
      message: t(item.kind === "resource" ? "RecycleBinPage.purgeMessageResource" : "RecycleBinPage.purgeMessage"),
      confirmText: t("RecycleBinPage.purge"),
      danger: true,
    });
    if (!ok) return;
    markPending(item.key, true);
    let succeeded = 0;
    try {
      await RecycleBinService.purge(item.kind, item.id);
      succeeded = 1;
      toast.success(t("RecycleBinPage.purged"));
    } catch (e) {
      toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    }
    await refreshAfter(succeeded);
    markPending(item.key, false);
  }

  /* 批量：沒有後端批量 API，逐筆依序送出（concurrency 1，不會同時打幾十個請求）；
     一筆失敗不影響其他筆，做完提示成功與失敗各幾筆（附第一個失敗原因），重抓清單並清掉勾選 */
  async function runBatchAction(action) {
    const targets = selectedItems;
    if (!targets.length || batchProgress) return;
    const restoring = action === "restore";
    if (!restoring) {
      /* 確認框寫筆數、勾到機器時補一句 PVE 會怎樣，最後列出名稱（最多 5 筆，其餘「等 N 筆」） */
      const names = targets.map((item) => item.name);
      const rest = names.length - BATCH_NAME_PREVIEW;
      const lines = [t("RecycleBinPage.batchPurgeMessage", { count: targets.length })];
      if (targets.some((item) => item.kind === "resource")) lines.push(t("RecycleBinPage.batchPurgeResourceNote"));
      lines.push(`${joinList(names.slice(0, BATCH_NAME_PREVIEW))}${rest > 0 ? ` ${t("RecycleBinPage.batchNamesMore", { count: rest })}` : ""}`);
      const ok = await confirm({
        title: t("RecycleBinPage.batchPurgeTitle", { count: targets.length }),
        message: lines.join("\n"),
        confirmText: t("RecycleBinPage.batchPurgeConfirm", { count: targets.length }),
        danger: true,
      });
      if (!ok) return;
    }
    setBatchProgress({ action, done: 0, total: targets.length });
    const res = await runBatch(
      targets,
      async (item) => {
        if (restoring) return RecycleBinService.restore(item.kind, item.id);
        try {
          return await RecycleBinService.purge(item.kind, item.id);
        } catch (error) {
          /* 上層先刪時附屬項目會被連帶刪除（例如環境刪掉時文件一併消失），
             這幾種的 404 只代表已經不在回收桶裡、目標已達成，不算失敗；
             其他種類的 404 可能只是 PVE 讀不到，項目還在回收桶，照舊算失敗 */
          if (isNotFound(error) && CASCADE_PURGED_KINDS.has(item.kind)) return null;
          throw error;
        }
      },
      {
        concurrency: 1,
        onProgress: ({ done, total }) => setBatchProgress({ action, done, total }),
      },
    );
    /* 還原的機器裡有已到期或快到期的：另外說是哪幾台要申請延期。永久刪除的回應沒有 notice。
       先跳這則再跳結果：結果會疊在上面、4 秒後收起，這則留得比較久 */
    restoreNotice.showSummary(
      res.results.filter((result) => result.ok && result.value?.notice).map((result) => result.item.name),
    );
    if (res.failed === 0) {
      toast.success(t(restoring ? "RecycleBinPage.batchRestoredToast" : "RecycleBinPage.batchPurgedToast", { count: res.succeeded }));
    } else {
      const firstError = res.results.find((result) => !result.ok)?.error;
      toast.error(t(restoring ? "RecycleBinPage.batchRestorePartialToast" : "RecycleBinPage.batchPurgePartialToast", {
        succeeded: res.succeeded,
        failed: res.failed,
        reason: firstError?.message ?? t("Error.generic", { ns: "common" }),
      }));
    }
    selection.clear();
    setBatchProgress(null);
    await refreshAfter(res.succeeded);
  }

  const table = useTable({
    features: baseFeatures,
    columns: canSeeAll ? adminColumns : userColumns,
    data: paged,
    getRowId: (item) => item.key,
    meta: {
      now,
      selectAll: {
        checked: selection.allSelected,
        indeterminate: selection.someSelected,
        disabled: batchRunning,
        onToggle: () => { if (!batchRunning) selection.toggleAll(); },
      },
      isSelected: selection.isSelected,
      onToggleSelect: (key, shiftKey) => { if (!batchRunning) selection.toggle(key, shiftKey); },
      selectionDisabled: batchRunning,
      isBusy: (key) => batchProgress != null || pendingKeys.has(key),
      onRestore: restoreOne,
      onPurge: purgeOne,
    },
  });
  const fit = useTableFit(canSeeAll ? ADMIN_FIT_COLUMNS : FIT_COLUMNS);

  /* 勾選狀態下（已勾了至少一筆）點整列也是勾選；列裡的按鈕照舊 */
  const rowClassName = (row) => [
    styles.tr,
    selection.isSelected(row.original.key) ? styles.trSelected : "",
    selection.selecting && !batchRunning ? styles.trClickable : "",
  ].filter(Boolean).join(" ");
  const rowProps = (row) => ({
    onClick: (event) => { if (!batchRunning) selection.rowClick(row.original.key, event); },
  });

  return (
    <div className={styles.page}>
      {/* 保留天數寫在標題下：有東西時也看得到（剩餘天數的 title 只有滑鼠看得到） */}
      <PageHeader
        title={t("RecycleBinPage.title")}
        subtitle={t("RecycleBinPage.subtitle", { days: retentionDays })}
      />

      {/* 平常是來源篩選＋搜尋；勾選後原地換成批量還原／永久刪除（同一個高度，表格不會跳）。
          回收桶是空的就不出現（沒有東西可篩） */}
      {items.length > 0 && (
        <DataToolbar
          selecting={batchRunning || selectedItems.length > 0}
          batch={(
            <BatchBar
              countLabel={t("RecycleBinPage.selectedCount", { count: batchProgress?.total ?? selectedItems.length })}
              onClear={selection.clear}
              progress={batchProgress && {
                text: t(batchProgress.action === "restore" ? "RecycleBinPage.batchRestoring" : "RecycleBinPage.batchPurging", batchProgress),
                done: batchProgress.done,
                total: batchProgress.total,
              }}
            >
              <BatchAction icon="restore_from_trash" label={t("RecycleBinPage.restore")} onClick={() => runBatchAction("restore")} />
              <BatchDivider />
              <BatchAction icon="delete_forever" label={t("RecycleBinPage.purge")} danger onClick={() => runBatchAction("purge")} />
            </BatchBar>
          )}
        >
          {/* 清單篩選一律分段切換＋數量徽章；來源多到放不下（管理員）時元件自己收成共用的下拉清單 */}
          {sourceOptions.length > 1 && (
            <SegmentedControl
              options={[
                { value: "all", label: t("RecycleBinPage.sourceAll"), badge: items.length },
                ...sourceOptions.map((kind) => ({ value: kind, label: kindLabel(t, kind), badge: counts.get(kind) })),
              ]}
              value={activeSource}
              onChange={changeSource}
              ariaLabel={t("RecycleBinPage.sourceLabel")}
            />
          )}
          <ToolbarSearch
            value={query}
            onChange={changeQuery}
            placeholder={t(canSeeAll ? "RecycleBinPage.searchPlaceholderAdmin" : "RecycleBinPage.searchPlaceholder")}
          />
        </DataToolbar>
      )}

      <div className={styles.content}>
        {view.loading ? (
          <LoadingState fullPage />
        ) : view.error ? (
          <ErrorState onRetry={view.retry} />
        ) : items.length === 0 ? (
          /* 保留多久已經寫在標題下，這裡只說是空的 */
          <EmptyState icon="delete_outline" title={t("RecycleBinPage.emptyTitle")} />
        ) : shown.length === 0 ? (
          <EmptyState
            icon="search_off"
            title={t("RecycleBinPage.noMatch")}
            action={filtering && (
              <button type="button" className={styles.clearBtn} onClick={clearFilters}>
                <MIcon name="search_off" size={16} />
                {t("EmptyState.clearFilters", { ns: "common" })}
              </button>
            )}
          />
        ) : (
          <>
            <div ref={fit.ref} className={styles.tableWrap}>
              <DataTable
                table={table}
                fit={fit}
                className={styles.table}
                rowClassName={rowClassName}
                rowProps={rowProps}
              />
            </div>
            {totalPages > 1 && !batchRunning && (
              <Pagination
                page={currentPage}
                totalPages={totalPages}
                info={t("RecycleBinPage.paginationInfo", { count: shown.length })}
                onChange={(nextPage) => { if (!batchRunning) setPage(nextPage); }}
              />
            )}
          </>
        )}
      </div>
    </div>
  );
}
