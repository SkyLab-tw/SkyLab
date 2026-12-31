import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./ResourceDetailPage.module.scss";
import MIcon from "../../../../components/MIcon";
import DataTable, { DataTableCells } from "../../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../../components/DataTable/features";
import { useTableFitContext } from "../../../../components/DataTable/TableFitContext";
import useTableFit from "../../../../hooks/useTableFit";
import Modal from "../../../../components/Modal/Modal";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import EmptyState from "../../../../components/EmptyState/EmptyState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import { ResourcesService } from "../../../../services/resources";
import { useToast } from "../../../../hooks/useToast";
import useDialogPresence from "../../../../hooks/useDialogPresence";
import { useConfirm } from "../../../../components/ConfirmDialog/ConfirmProvider";
import { useJobs } from "../../../../components/Jobs/JobsProvider";
import { formatDateTime } from "../../../../utils/formatDate";
import { useTrashedToast } from "../../../../hooks/useTrashedToast";
import { findActiveBackupJob, formatBackupSize } from "./backupFormat";
import {
  invalidateResourceGpuCaches,
  useBackupsQuery,
  useLoadError,
  useQueryErrorEffect,
  useResourceQuery,
} from "../../../../queries/resourceDetail";
import { ACTIVE_JOB_STATUSES, useJobDetailQuery, useJobsQuery } from "../../../../queries/jobs";
import { BACKUP_FIT_COLUMNS } from "./tableFit";

/* 備份／還原任務的 kind 與進行中狀態（pending 含排隊中：worker 名額用滿時可能排很久，不能當成已結束） */
const BACKUP_JOB_KINDS = Object.freeze(["resource_backup", "resource_restore"]);
const ACTIVE_BACKUP_JOB_STATUSES = Object.freeze(["pending", "running", "blocked"]);
/* 含 pending 的任務清單輪詢間隔：全站的執行中清單只留 running，排隊中的任務只能靠這裡看到 */
const ACTIVE_BACKUP_JOBS_POLL_MS = 5000;
/* 追蹤剛送出任務的詳情輪詢間隔：還沒查到狀態或上次查詢失敗時也要繼續查，
   不能像任務詳情對話框那樣在第一次載入失敗就停下，否則畫面會一直鎖住 */
const TRACKED_BACKUP_JOB_POLL_MS = 5000;
function trackedBackupJobPollInterval(query) {
  const status = query.state?.data?.item?.status;
  return status && !ACTIVE_JOB_STATUSES.has(status) ? false : TRACKED_BACKUP_JOB_POLL_MS;
}
const DESCRIPTION_MAX_LENGTH = 120;
const EMPTY = Object.freeze([]);

/* ── 備份清單的欄位（模組層級：cell／header 會被當成元件掛載，render 裡新建會整格重掛） ── */
function BackupHeader({ column }) {
  const { t } = useTranslation("personal");
  return t(column.columnDef.meta.labelKey);
}

/* 建立時間欄：時間，接著是窄版收起的大小、描述（各一行）；卡片上也是這三行 */
function BackupCreatedCell({ row }) {
  const fit = useTableFitContext();
  const { created_at: createdAt, size, description } = row.original;
  return (
    <>
      <span className={styles.rowTitle}>{createdAt ? formatDateTime(createdAt * 1000) : "—"}</span>
      {fit.isFolded("size") && <span className={styles.foldedLine}>{formatBackupSize(size)}</span>}
      {fit.isFolded("description") && description ? (
        <span className={styles.foldedLine}>{description}</span>
      ) : null}
    </>
  );
}

/* 操作鈕的鎖定狀態與處理函式是分頁層級的，經 BackupRow 的 rowState 傳進來 */
function BackupActionsCell({ rowState }) {
  const { t } = useTranslation("personal");
  const { locked, canManage, onRestore, onDelete } = rowState;
  /* 沒有管理權時（例如班級成員的課堂機）後端會擋下還原與刪除，只留清單 */
  if (!canManage) return null;
  return (
    <>
      <button type="button" className={styles.btnSecondary} disabled={locked} onClick={onRestore}>
        <MIcon name="history" size={14} />
        {t("BackupsTab.restore")}
      </button>
      <button type="button" className={styles.btnDangerOutline} disabled={locked} onClick={onDelete}>
        <MIcon name="delete_outline" size={14} />
        {t("BackupsTab.delete")}
      </button>
    </>
  );
}

const columnHelper = createColumnHelper();
const BACKUP_COLUMNS = columnHelper.columns([
  columnHelper.accessor("created_at", {
    header: BackupHeader,
    cell: BackupCreatedCell,
    meta: { labelKey: "BackupsTab.colCreatedAt", thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("description", {
    header: BackupHeader,
    cell: (info) => info.getValue() || "—",
    meta: { labelKey: "BackupsTab.colDesc", thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.accessor("size", {
    header: BackupHeader,
    cell: (info) => formatBackupSize(info.getValue()),
    meta: { labelKey: "BackupsTab.colSize", thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.display({
    id: "actions",
    header: BackupHeader,
    cell: BackupActionsCell,
    meta: { labelKey: "BackupsTab.colActions", align: "end", thClassName: styles.th, tdClassName: `${styles.td} ${styles.tdActions}` },
  }),
]);

const getBackupId = (backup) => backup.volid;

/* 鎖定狀態是分頁層級的、清單資料沒變也會變：經列元件的 props 進 rowState，cell 才會跟著重繪 */
function BackupRow({ row, backup, locked, canManage, onRestore, onDelete }) {
  return (
    <tr className={styles.tr}>
      <DataTableCells
        row={row}
        rowState={{
          locked,
          canManage,
          onRestore: () => onRestore(backup),
          onDelete: () => onDelete(backup),
        }}
      />
    </tr>
  );
}

/**
 * 備份分頁：快照不能用的機器以備份當還原點（由 ResourceDetailPage 依後端的
 * snapshot-capability／backup-capability 決定要不要掛載）。
 *
 * 備份與還原都是幾分鐘起跳的背景任務：送出後只會拿到任務 id，進度在「背景任務」看；
 * 這裡靠全站的執行中任務清單（useJobs）知道這台機器的任務何時結束，再重抓備份清單。
 * capability＝後端回的 { requires_shutdown, max_count }。
 */
export default function BackupsTab({ vmid, toolbar, capability, onOperationFailed }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const confirm = useConfirm();
  const queryClient = useQueryClient();
  const jobs = useJobs()?.items;
  const [createOpen, setCreateOpen] = useState(false);
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  /* 剛送出的備份／還原任務（kind:task_id）：送出後到出現在任務清單之間的空窗靠它鎖住，
     並以任務詳情的狀態判斷是否真的進入終態，排隊中（pending）也算進行中 */
  const [submittedJobId, setSubmittedJobId] = useState(null);
  const createDialog = useDialogPresence(createOpen);
  /* 用 ref 持有 callback：不讓它的 identity 進 effect 的依賴 */
  const onOperationFailedRef = useRef(onOperationFailed);
  useEffect(() => {
    onOperationFailedRef.current = onOperationFailed;
  }, [onOperationFailed]);

  /* 管理權決定要不要畫寫入按鈕：與頁面共用同一份詳情快取；查不到時先照能管理顯示，
     各寫入端點自己會擋權限。課堂機的班級成員 can_manage 為 false */
  const resourceQuery = useResourceQuery(vmid, { refetchInterval: false });
  const canManage = resourceQuery.data?.can_manage !== false;
  /* 備份清單：每次載入失敗都提示並請上層重查可用性；已有清單時沿用，
     從沒載到就失敗時顯示錯誤畫面（不把失敗當成空清單） */
  const backupsQuery = useBackupsQuery(vmid);
  useQueryErrorEffect(backupsQuery, (e) => {
    toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    onOperationFailedRef.current?.();
  });
  const { error: loadError, retry } = useLoadError(backupsQuery);
  const backups = backupsQuery.data ?? null;
  const { refetch } = backupsQuery;
  const backupTable = useTable({
    features: baseFeatures,
    columns: BACKUP_COLUMNS,
    data: backups ?? EMPTY,
    getRowId: getBackupId,
  });
  const fit = useTableFit(BACKUP_FIT_COLUMNS);

  /* 含 pending 的任務清單：離開分頁再回來、或任務還在排隊時，全站的執行中清單看不到它，
     靠這裡（以及送出後追蹤的任務詳情）判斷這台機器有沒有備份／還原在進行中 */
  const activeBackupJobsQuery = useJobsQuery(
    { kinds: BACKUP_JOB_KINDS, statuses: ACTIVE_BACKUP_JOB_STATUSES, limit: 200 },
    { refetchInterval: ACTIVE_BACKUP_JOBS_POLL_MS },
  );
  const trackedJobQuery = useJobDetailQuery(submittedJobId, {
    enabled: submittedJobId != null,
    refetchInterval: trackedBackupJobPollInterval,
  });
  const trackedStatus = submittedJobId ? trackedJobQuery.data?.item?.status : undefined;
  /* 還沒查到狀態（送出後的第一下、或查詢失敗）一律當作進行中，不可因查不到就解鎖 */
  const trackedActive = submittedJobId != null
    && (!trackedStatus || ACTIVE_JOB_STATUSES.has(trackedStatus));
  useEffect(() => {
    if (!submittedJobId) return;
    /* 詳情回 404 表示任務紀錄已不存在，不會有終態可等：清除追蹤，改由含 pending 的任務清單判斷 */
    if (trackedJobQuery.error?.status === 404) {
      setSubmittedJobId(null);
      return;
    }
    if (trackedStatus && !ACTIVE_JOB_STATUSES.has(trackedStatus)) {
      setSubmittedJobId(null);
    }
  }, [submittedJobId, trackedStatus, trackedJobQuery.error]);

  /* 這台機器的備份／還原任務跑完（從進行中清單消失）就重抓清單 */
  const taskActive = Boolean(
    findActiveBackupJob([...(jobs ?? []), ...(activeBackupJobsQuery.data?.items ?? [])], vmid),
  ) || trackedActive;
  const wasActiveRef = useRef(false);
  useEffect(() => {
    if (wasActiveRef.current && !taskActive) {
      refetch();
      invalidateResourceGpuCaches(queryClient, vmid);
    }
    wasActiveRef.current = taskActive;
  }, [taskActive, refetch, queryClient, vmid]);

  const locked = busy || taskActive;
  const limit = capability?.max_count ?? null;
  const atLimit = limit != null && (backups?.length ?? 0) >= limit;

  /* successMsg 可以是函式：拿到回應自己決定怎麼提示（刪除要帶「復原」鈕） */
  const run = async (fn, successMsg, { queuesTask = false, jobKind, after } = {}) => {
    setBusy(true);
    try {
      const result = await fn();
      if (typeof successMsg === "function") successMsg(result);
      else toast.success(successMsg);
      after?.();
      /* 入列的任務要追蹤到終態才解鎖（排隊中也算進行中）；沒有 task_id 時
         靠含 pending 的任務清單判斷，不用時間保底猜它跑完 */
      if (queuesTask) {
        if (result?.task_id && jobKind) setSubmittedJobId(`${jobKind}:${result.task_id}`);
      } else await refetch();
    } catch (e) {
      toast.error(e?.message ?? t("BackupsTab.operationFailed"));
      onOperationFailedRef.current?.();
      if (queuesTask) invalidateResourceGpuCaches(queryClient, vmid);
    } finally {
      setBusy(false);
    }
  };

  async function handleRestore(backup) {
    const ok = await confirm({
      title: t("BackupsTab.restoreConfirmTitle"),
      message: t("BackupsTab.restoreConfirmDesc", {
        time: backup.created_at ? formatDateTime(backup.created_at * 1000) : "—",
      }),
      confirmText: t("BackupsTab.restore"),
      danger: true,
    });
    if (ok) {
      run(() => ResourcesService.restoreBackup(vmid, backup.volid), t("BackupsTab.restoreQueued"), {
        queuesTask: true,
        jobKind: "resource_restore",
      });
    }
  }

  async function handleDelete(backup) {
    const ok = await confirm({
      title: t("BackupsTab.deleteConfirmTitle"),
      message: t("BackupsTab.deleteConfirmDesc"),
      confirmText: t("BackupsTab.delete"),
      danger: true,
    });
    if (!ok) return;
    const name = t("BackupsTab.backupToastName", {
      time: backup.created_at ? formatDateTime(backup.created_at * 1000) : "—",
    });
    run(() => ResourcesService.deleteBackup(vmid, backup.volid), (result) => {
      /* trash_id：這份備份在回收桶的 id，提示上按「復原」直接放回來（舊版後端沒回就只提示） */
      if (result?.trash_id) trashedToast({ items: [{ kind: "backup", id: result.trash_id }], name, onRestored: refetch });
      else toast.success(t("BackupsTab.backupDeleted"));
    });
  }

  /* 取消或點背景關閉時一併清空表單，下次開啟不會殘留上一輪填到一半的內容 */
  const closeCreate = () => {
    setCreateOpen(false);
    setDescription("");
  };

  const handleCreate = () => {
    run(
      () => ResourcesService.createBackup(vmid, { description: description.trim() || undefined }),
      t("BackupsTab.backupQueued"),
      { queuesTask: true, jobKind: "resource_backup", after: closeCreate },
    );
  };

  if (loadError) return <ErrorState onRetry={() => retry()} />;
  if (backups === null) return <LoadingState />;

  const createButton = (
    <button
      type="button"
      className={styles.btnPrimary}
      disabled={locked || atLimit}
      title={atLimit ? t("BackupsTab.limitReachedHint", { limit }) : undefined}
      onClick={() => setCreateOpen(true)}
    >
      <MIcon name="add" size={14} />
      {t("BackupsTab.createBackup")}
    </button>
  );

  return (
    <div className={styles.tabStack}>
      {/* 操作按鈕 portal 到分頁列右側的工具槽，與分頁切換器同列 */}
      {toolbar && canManage && createPortal(createButton, toolbar)}

      <p className={styles.rpHint}>
        <MIcon name="info" size={14} />
        {t("BackupsTab.notice")}
      </p>
      {capability?.requires_shutdown && (
        <p className={styles.rpHint}>
          <MIcon name="power_settings_new" size={14} />
          {t("BackupsTab.shutdownNotice")}
        </p>
      )}
      {taskActive && (
        <p className={styles.rpHint} role="status">
          <MIcon name="sync" size={14} />
          {t("BackupsTab.inProgress")}
        </p>
      )}

      <div className={styles.card}>
        {backups.length === 0 ? (
          <EmptyState
            icon="backup"
            title={t("BackupsTab.emptyTitle")}
            action={
              canManage ? (
                <button
                  type="button"
                  className={styles.btnPrimary}
                  disabled={locked}
                  onClick={() => setCreateOpen(true)}
                >
                  <MIcon name="add" size={14} />
                  {t("BackupsTab.createBackup")}
                </button>
              ) : undefined
            }
          />
        ) : (
          <div ref={fit.ref} className={styles.tableFit}>
            <DataTable
              table={backupTable}
              fit={fit}
              className={styles.table}
              renderRow={(row) => (
                <BackupRow
                  key={row.id}
                  row={row}
                  backup={row.original}
                  locked={locked}
                  canManage={canManage}
                  onRestore={handleRestore}
                  onDelete={handleDelete}
                />
              )}
            />
          </div>
        )}
      </div>

      {createDialog.open && (
        <Modal
          as="form"
          onSubmit={(e) => { e.preventDefault(); handleCreate(); }}
          closing={createDialog.closing}
          onClose={closeCreate}
          title={t("BackupsTab.createTitle")}
          description={t("BackupsTab.createDesc")}
          actions={
            <>
              <button type="button" className={styles.btnSecondary} onClick={closeCreate}>
                {t("BackupsTab.cancel")}
              </button>
              <button type="submit" className={styles.btnPrimary} disabled={locked}>
                {busy ? t("BackupsTab.submitting") : t("BackupsTab.create")}
              </button>
            </>
          }
        >
          <div className={styles.field}>
            <label htmlFor="backup-desc">{t("BackupsTab.descLabel")}</label>
            <textarea
              id="backup-desc"
              rows={3}
              maxLength={DESCRIPTION_MAX_LENGTH}
              placeholder={t("BackupsTab.descPlaceholder")}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
        </Modal>
      )}
    </div>
  );
}
