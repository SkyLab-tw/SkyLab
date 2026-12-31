import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./ResourceDetailPage.module.scss";
import DataTable from "../../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../../components/DataTable/features";
import { useTableFitContext } from "../../../../components/DataTable/TableFitContext";
import useTableFit from "../../../../hooks/useTableFit";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import EmptyState from "../../../../components/EmptyState/EmptyState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { isNotFound } from "../../../../services/api";
import { useResourceAuditLogsQuery } from "../../../../queries/auditLogs";
import { useLoadError } from "../../../../hooks/useQueryLoadState";
import { formatDateTime } from "../../../../utils/formatDate";
import { actionBadgeClass, actionLabel } from "./auditActions";
import { AUDIT_CARD_DETAILS, AUDIT_FIT_COLUMNS } from "./tableFit";

const LOG_PARAMS = Object.freeze({ skip: 0, limit: 100 });
const EMPTY = Object.freeze([]);

/* ── 欄位定義（模組層級：cell／header 會被當成元件掛載，render 裡新建會整格重掛） ── */
function AuditHeader({ column }) {
  const { t } = useTranslation("personal");
  return t(column.columnDef.meta.labelKey);
}

function operatorName(log, t) {
  return log.user_full_name || log.user_email || t("AuditLogsTab.system");
}

function AuditOperatorCell({ row }) {
  const { t } = useTranslation("personal");
  const log = row.original;
  return (
    <div className={styles.userCell}>
      <span className={styles.userName}>{operatorName(log, t)}</span>
      <span className={styles.userEmail} title={log.user_email ?? undefined}>{log.user_email}</span>
    </div>
  );
}

function AuditActionBadge({ action }) {
  const { t } = useTranslation("personal");
  return (
    <span className={`${styles.badge} ${styles.badgeWrap} ${styles[actionBadgeClass(action)]}`}>
      {actionLabel(action, t)}
    </span>
  );
}

function AuditActionCell({ row }) {
  return <AuditActionBadge action={row.original.action} />;
}

/* 時間欄：窄版收起的操作者寫在時間底下。
   卡片上整張卡片都由這一格畫：第一行時間＋動作徽章（放不下時徽章換到下一行），底下操作者、詳細全文；
   詳細欄在卡片上不畫（空格由 table-cards 藏起來，這一格才拿得到整行寬） */
function AuditTimeCell({ row }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const log = row.original;
  if (fit.cards) {
    return (
      <>
        <span className={styles.cardHead}>
          <span className={styles.rowTitle}>{formatDateTime(log.created_at)}</span>
          <AuditActionBadge action={log.action} />
        </span>
        <span className={styles.foldedLine}>{operatorName(log, t)}</span>
        {log.details ? <span className={styles.cardText}>{log.details}</span> : null}
      </>
    );
  }
  return (
    <>
      {formatDateTime(log.created_at)}
      {fit.isFolded("operator") && <span className={styles.foldedLine}>{operatorName(log, t)}</span>}
    </>
  );
}

/* 詳細欄：窄版收起的動作徽章畫在內容上方；內容單行截斷，全文在 td 的 title */
function AuditDetailsCell({ row }) {
  const fit = useTableFitContext();
  const log = row.original;
  if (fit.cards) return null;
  return (
    <>
      {fit.isFolded("action") && (
        <span className={styles.foldedBadge}><AuditActionBadge action={log.action} /></span>
      )}
      <span className={styles.detailText}>{log.details}</span>
    </>
  );
}

const columnHelper = createColumnHelper();
const AUDIT_COLUMNS = columnHelper.columns([
  columnHelper.accessor("created_at", {
    header: AuditHeader,
    cell: AuditTimeCell,
    meta: { labelKey: "AuditLogsTab.colTime", thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.display({
    id: "operator",
    header: AuditHeader,
    cell: AuditOperatorCell,
    meta: { labelKey: "AuditLogsTab.colOperator", thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.display({
    id: "action",
    header: AuditHeader,
    cell: AuditActionCell,
    meta: { labelKey: "AuditLogsTab.colAction", thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("details", {
    header: AuditHeader,
    cell: AuditDetailsCell,
    /* 詳細內容會被截斷，整段放 td 的 title */
    meta: {
      labelKey: "AuditLogsTab.colDetails",
      thClassName: styles.th,
      tdClassName: styles.td,
      tdProps: (row) => ({ title: row.original.details }),
    },
  }),
]);

const getLogId = (log) => String(log.id);
const logRowClassName = () => styles.tr;

export default function AuditLogsTab({ vmid }) {
  const { t } = useTranslation("personal");
  /* 進分頁時抓一次（與原本相同不輪詢）；回到分頁時先顯示快取，過期才在背景重抓 */
  const logsQuery = useResourceAuditLogsQuery(vmid, LOG_PARAMS, { refetchInterval: false });
  const logs = logsQuery.data ?? null;
  /* 從沒載到就失敗才顯示錯誤；切回視窗等重抓期間維持錯誤畫面、不閃轉圈圈（見 useLoadError） */
  const { error, retry } = useLoadError(logsQuery);
  const logTable = useTable({
    features: baseFeatures,
    columns: AUDIT_COLUMNS,
    data: logs?.data ?? EMPTY,
    getRowId: getLogId,
  });

  const fit = useTableFit(AUDIT_FIT_COLUMNS);

  if (error) return isNotFound(error) ? <NotFoundState /> : <ErrorState onRetry={() => retry()} />;
  if (!logs) return <LoadingState />;

  return (
    <div className={styles.tabStack}>
      <div className={styles.card}>
        {logs.data.length === 0 ? (
          <EmptyState icon="receipt_long" title={t("AuditLogsTab.empty")} />
        ) : (
          <div ref={fit.ref} className={styles.tableFit}>
            <DataTable
              table={logTable}
              fit={fit}
              className={styles.table}
              rowClassName={logRowClassName}
              cardDetails={AUDIT_CARD_DETAILS}
            />
          </div>
        )}
      </div>
    </div>
  );
}
