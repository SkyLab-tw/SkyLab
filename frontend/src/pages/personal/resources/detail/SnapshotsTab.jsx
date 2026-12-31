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
import { focusInvalidField } from "../../../../utils/focusField";
import { useConfirm } from "../../../../components/ConfirmDialog/ConfirmProvider";
import { formatDateTime } from "../../../../utils/formatDate";
import { useAuth } from "../../../../contexts/AuthContext";
import { canTeachUser, isAdminUser } from "../../../../utils/roles";
import {
  invalidateResourceGpuCaches,
  useLoadError,
  useQueryErrorEffect,
  useResourceQuery,
  useSnapshotsQuery,
} from "../../../../queries/resourceDetail";
import { useJobs } from "../../../../components/Jobs/JobsProvider";
import { ACTIVE_JOB_STATUSES, useJobDetailQuery, useJobsQuery } from "../../../../queries/jobs";
import { SNAPSHOT_FIT_COLUMNS } from "./tableFit";

const INIT_SNAPSHOT_NAME = "skylab-init";
/* 與後端快照名稱規則相同：英文字母開頭、2 到 40 字元，只能用英數、底線與連字號 */
const SNAPSHOT_NAME_PATTERN = /^[A-Za-z][A-Za-z0-9_-]{1,39}$/;
const SNAPSHOT_NAME_MAX_LENGTH = 40;
const DESCRIPTION_MAX_LENGTH = 255;
/* 含 pending 的任務清單輪詢間隔：全站的執行中清單只留 running，排隊中的重設任務只能靠這裡看到 */
const RESET_JOBS_POLL_MS = 5000;
/* 追蹤剛送出重設任務的詳情輪詢間隔：還沒查到狀態或上次查詢失敗時也要繼續查，
   不能像任務詳情對話框那樣在第一次載入失敗就停下，否則畫面會一直鎖住 */
const TRACKED_RESET_JOB_POLL_MS = 5000;
function trackedResetJobPollInterval(query) {
  const status = query.state?.data?.item?.status;
  return status && !ACTIVE_JOB_STATUSES.has(status) ? false : TRACKED_RESET_JOB_POLL_MS;
}
/* 反挖礦自動建立的存證快照（後端 MINING_SNAPSHOT_PREFIX）：只有管理員能刪，不佔快照配額 */
const MINING_SNAPSHOT_PREFIX = "mining-";

const isMiningEvidence = (name) => typeof name === "string" && name.startsWith(MINING_SNAPSHOT_PREFIX);
const EMPTY = Object.freeze([]);

/* ── 快照清單的欄位（模組層級：cell／header 會被當成元件掛載，render 裡新建會整格重掛） ── */
function SnapshotHeader({ column }) {
  const { t } = useTranslation("personal");
  return t(column.columnDef.meta.labelKey);
}

/* 名稱欄：名稱與徽章，接著是窄版收起的建立時間、描述（各一行）；卡片上也是這三行 */
function SnapshotNameCell({ row }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { name, snaptime, description } = row.original;
  return (
    <>
    <span className={styles.snapName}>
      {name}
      {name === INIT_SNAPSHOT_NAME && (
        <span className={`${styles.badge} ${styles.badge_info}`}>
          <MIcon name="verified_user" size={12} />
          {t("SnapshotsTab.protected")}
        </span>
      )}
      {isMiningEvidence(name) && (
        <span
          className={`${styles.badge} ${styles.badge_danger}`}
          title={t("SnapshotsTab.evidenceHint")}
        >
          <MIcon name="policy" size={12} />
          {t("SnapshotsTab.evidence")}
        </span>
      )}
    </span>
    {fit.isFolded("snaptime") && snaptime ? (
      <span className={styles.foldedLine}>{formatDateTime(snaptime * 1000)}</span>
    ) : null}
    {fit.isFolded("description") && description ? (
      <span className={styles.foldedLine}>{description}</span>
    ) : null}
    </>
  );
}

/* 操作中狀態與處理函式是分頁層級的，經 SnapshotRow 的 rowState 傳進來 */
function SnapshotActionsCell({ rowState }) {
  const { t } = useTranslation("personal");
  const { busy, canDelete, canManage, onRollback, onDelete } = rowState;
  /* 沒有管理權時（例如班級成員的課堂機）後端會擋下還原與刪除，只留清單 */
  if (!canManage) return null;
  return (
    <>
      <button type="button" className={styles.btnSecondary} disabled={busy} onClick={onRollback}>
        <MIcon name="history" size={14} />
        {t("SnapshotsTab.restore")}
      </button>
      {canDelete && (
        <button type="button" className={styles.btnDangerOutline} disabled={busy} onClick={onDelete}>
          <MIcon name="delete_outline" size={14} />
          {t("SnapshotsTab.delete")}
        </button>
      )}
    </>
  );
}

const columnHelper = createColumnHelper();
const SNAPSHOT_COLUMNS = columnHelper.columns([
  columnHelper.accessor("name", {
    header: SnapshotHeader,
    cell: SnapshotNameCell,
    meta: { labelKey: "SnapshotsTab.colName", thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("description", {
    header: SnapshotHeader,
    cell: (info) => info.getValue() || "—",
    meta: { labelKey: "SnapshotsTab.colDesc", thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.accessor("snaptime", {
    header: SnapshotHeader,
    cell: (info) => (info.getValue() ? formatDateTime(info.getValue() * 1000) : "—"),
    meta: {
      labelKey: "SnapshotsTab.colCreatedAt",
      thClassName: styles.th,
      tdClassName: `${styles.td} ${styles.mutedCell} ${styles.nowrapCell}`,
    },
  }),
  columnHelper.display({
    id: "actions",
    header: SnapshotHeader,
    cell: SnapshotActionsCell,
    meta: { labelKey: "SnapshotsTab.colActions", align: "end", thClassName: styles.th, tdClassName: `${styles.td} ${styles.tdActions}` },
  }),
]);

const getSnapshotId = (snap) => snap.name;

/* busy／isAdmin 是分頁層級的、清單資料沒變也會變：經列元件的 props 進 rowState，cell 才會跟著重繪 */
function SnapshotRow({ row, snap, busy, isAdmin, canManage, onRollback, onDelete }) {
  /* 初始快照不可刪；反挖礦存證快照只有管理員能刪 */
  const canDelete = snap.name !== INIT_SNAPSHOT_NAME && (isAdmin || !isMiningEvidence(snap.name));
  return (
    <tr className={styles.tr}>
      <DataTableCells
        row={row}
        rowState={{
          busy,
          canDelete,
          canManage,
          onRollback: () => onRollback(snap.name),
          onDelete: () => onDelete(snap.name),
        }}
      />
    </tr>
  );
}

/**
 * 快照分頁。只有機器當下能用快照時才會被掛載（由 ResourceDetailPage 依後端的
 * snapshot-capability 決定）；onOperationFailed 讓上層在任何快照操作失敗後重新確認
 * 可用性——中途變成不可用（例如磁碟被搬到不支援快照的 storage）時整個分頁會被收起。
 */
export default function SnapshotsTab({ vmid, toolbar, onOperationFailed }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  const queryClient = useQueryClient();
  const jobs = useJobs()?.items;
  /* 用 ref 持有 callback：不讓它的 identity 進 effect 的依賴 */
  const onOperationFailedRef = useRef(onOperationFailed);
  useEffect(() => {
    onOperationFailedRef.current = onOperationFailed;
  }, [onOperationFailed]);
  const [createOpen, setCreateOpen] = useState(false);
  const [snapname, setSnapname] = useState("");
  const [nameInvalid, setNameInvalid] = useState(false);
  const snapnameRef = useRef(null);
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  /* 剛送出的重設任務（kind:task_id）：送出後到出現在任務清單之間的空窗靠它鎖住，
     並以任務詳情的狀態判斷是否真的進入終態，排隊中（pending）也算進行中 */
  const [submittedResetJobId, setSubmittedResetJobId] = useState(null);
  const createDialog    = useDialogPresence(createOpen);

  /* 管理權決定要不要畫寫入按鈕：與頁面共用同一份詳情快取；查不到時先照能管理顯示，
     各寫入端點自己會擋權限。課堂機的班級成員 can_manage 為 false */
  const resourceQuery = useResourceQuery(vmid, { refetchInterval: false });
  const canManage = resourceQuery.data?.can_manage !== false;
  /* 快照清單：每次載入失敗都提示並請上層重查可用性；已有清單時沿用，
     從沒載到就失敗時顯示錯誤畫面（不把失敗當成空清單） */
  const snapshotsQuery = useSnapshotsQuery(vmid);
  useQueryErrorEffect(snapshotsQuery, (e) => {
    toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    onOperationFailedRef.current?.();
  });
  const { error: loadError, retry } = useLoadError(snapshotsQuery);
  const snapshots = snapshotsQuery.data ?? null;
  const load = () => snapshotsQuery.refetch();
  const snapshotTable = useTable({
    features: baseFeatures,
    columns: SNAPSHOT_COLUMNS,
    data: snapshots ?? EMPTY,
    getRowId: getSnapshotId,
  });
  const fit = useTableFit(SNAPSHOT_FIT_COLUMNS);

  const hasInitSnapshot = (snapshots ?? []).some((s) => s.name === INIT_SNAPSHOT_NAME);

  /* reset-to-init 是背景任務：送出時先失效，任務從進行中消失時再失效一次，
     避免第一份重抓剛好落在背景寫入前、又把舊 GPU 資料標成 fresh。
     判斷用含 pending 的任務清單與剛送出任務的詳情：排隊中的任務（worker 名額用滿時可能排很久）
     全站的執行中清單看不到，不能用時間保底猜它跑完 */
  const activeResetJobsQuery = useJobsQuery(
    { kinds: ["resource_reset"], statuses: ["pending", "running", "blocked"], limit: 200 },
    { refetchInterval: RESET_JOBS_POLL_MS },
  );
  const trackedResetQuery = useJobDetailQuery(submittedResetJobId, {
    enabled: submittedResetJobId != null,
    refetchInterval: trackedResetJobPollInterval,
  });
  const trackedResetStatus = submittedResetJobId ? trackedResetQuery.data?.item?.status : undefined;
  /* 還沒查到狀態（送出後的第一下、或查詢失敗）一律當作進行中，不可因查不到就解鎖 */
  const trackedResetActive = submittedResetJobId != null
    && (!trackedResetStatus || ACTIVE_JOB_STATUSES.has(trackedResetStatus));
  useEffect(() => {
    if (!submittedResetJobId) return;
    /* 詳情回 404 表示任務紀錄已不存在，不會有終態可等：清除追蹤，改由含 pending 的任務清單判斷 */
    if (trackedResetQuery.error?.status === 404) {
      setSubmittedResetJobId(null);
      return;
    }
    if (trackedResetStatus && !ACTIVE_JOB_STATUSES.has(trackedResetStatus)) {
      setSubmittedResetJobId(null);
    }
  }, [submittedResetJobId, trackedResetStatus, trackedResetQuery.error]);

  const resetTaskActive = trackedResetActive || [...(jobs ?? []), ...(activeResetJobsQuery.data?.items ?? [])].some(
    (job) => job?.kind === "resource_reset" && Number(job?.meta?.vmid) === Number(vmid),
  );
  const wasResetTaskActiveRef = useRef(false);
  useEffect(() => {
    if (wasResetTaskActiveRef.current && !resetTaskActive) {
      invalidateResourceGpuCaches(queryClient, vmid);
    }
    wasResetTaskActiveRef.current = resetTaskActive;
  }, [resetTaskActive, queryClient, vmid]);

  /* after 拿到操作的回應（例如還原快照的 warning） */
  const run = async (fn, successMsg, after, invalidateGpu = false) => {
    setBusy(true);
    try {
      const res = await fn();
      toast.success(successMsg);
      after?.(res);
      await load();
    } catch (e) {
      if (e?.timeout || e?.status === 408) {
        /* 逾時只代表瀏覽器等不及，後端可能還在等 PVE 任務結束：重抓清單並提示可能仍在執行，不要當成失敗 */
        toast.warning(t("SnapshotsTab.operationTimeout"));
        await load();
      } else {
        toast.error(e?.message ?? t("SnapshotsTab.operationFailed"));
      }
      onOperationFailedRef.current?.();
    } finally {
      if (invalidateGpu) await invalidateResourceGpuCaches(queryClient, vmid);
      setBusy(false);
    }
  };

  async function handleReset() {
    const ok = await confirm({
      title: t("SnapshotsTab.resetConfirmTitle"),
      message: t("SnapshotsTab.resetConfirmDesc"),
      confirmText: t("SnapshotsTab.reset"),
      danger: true,
    });
    if (ok) {
      run(
        () => ResourcesService.resetToInit(vmid),
        t("SnapshotsTab.resetTaskQueued"),
        (res) => { if (res?.task_id) setSubmittedResetJobId(`resource_reset:${res.task_id}`); },
        true,
      );
    }
  }

  async function handleRollback(name) {
    const ok = await confirm({
      title: t("SnapshotsTab.rollbackConfirmTitle", { name }),
      message: t("SnapshotsTab.rollbackConfirmDesc"),
      confirmText: t("SnapshotsTab.restore"),
      danger: true,
    });
    /* 還原成功、但顯卡沒有恢復成最近一次調整的樣子時，後端在 warning 放一句說明（已在地化）：
       成功通知之外再跳一則警告 */
    if (ok) {
      run(
        () => ResourcesService.rollbackSnapshot(vmid, name),
        t("SnapshotsTab.rollbackStarted"),
        (res) => { if (res?.warning) toast.warning(res.warning); },
        true,
      );
    }
  }

  async function handleDeleteSnap(name) {
    const ok = await confirm({
      title: t("SnapshotsTab.deleteConfirmTitle", { name }),
      message: t("SnapshotsTab.deleteConfirmDesc"),
      confirmText: t("SnapshotsTab.delete"),
      danger: true,
    });
    if (ok) run(() => ResourcesService.deleteSnapshot(vmid, name), t("SnapshotsTab.snapshotDeleted"));
  }

  /* 取消或點背景關閉時一併清空表單，下次開啟不會殘留上一輪填到一半的內容 */
  const closeCreate = () => {
    setCreateOpen(false);
    setSnapname("");
    setDescription("");
    setNameInvalid(false);
  };

  const handleCreate = () => {
    const name = snapname.trim();
    if (!SNAPSHOT_NAME_PATTERN.test(name)) {
      setNameInvalid(true);
      focusInvalidField(snapnameRef.current);
      return;
    }
    run(
      () =>
        ResourcesService.createSnapshot(vmid, {
          snapname: name,
          description: description || undefined,
          vmstate: false,
        }),
      t("SnapshotsTab.snapshotCreating"),
      closeCreate,
    );
  };

  if (loadError) return <ErrorState onRetry={() => retry()} />;
  if (snapshots === null) return <LoadingState />;

  return (
    <div className={styles.tabStack}>
      {/* 操作按鈕 portal 到分頁列右側的工具槽，與分頁切換器同列 */}
      {toolbar && createPortal(
        <>
          <button
            type="button"
            className={styles.btnSecondary}
            disabled={!hasInitSnapshot || busy}
            title={hasInitSnapshot ? undefined : t("SnapshotsTab.noInitSnapshotHint")}
            onClick={handleReset}
          >
            <MIcon name="restart_alt" size={14} />
            {t("SnapshotsTab.oneClickReset")}
          </button>
          {/* 建立初始快照後端只給老師與管理員、且要管理權；學生或沒有管理權的人不要畫必定失敗的按鈕 */}
          {canTeachUser(user) && canManage && !hasInitSnapshot && (
            <button
              type="button"
              className={styles.btnSecondary}
              disabled={busy}
              onClick={() =>
                run(() => ResourcesService.createInitSnapshot(vmid), t("SnapshotsTab.initSnapshotCreated"))
              }
            >
              {t("SnapshotsTab.createInitSnapshot")}
            </button>
          )}
          {canManage && (
            <button
              type="button"
              className={styles.btnPrimary}
              onClick={() => { setNameInvalid(false); setCreateOpen(true); }}
            >
              <MIcon name="add" size={14} />
              {t("SnapshotsTab.createSnapshot")}
            </button>
          )}
        </>,
        toolbar,
      )}
      <div className={styles.card}>
        {snapshots.length === 0 ? (
          <EmptyState icon="photo_camera" title={t("SnapshotsTab.emptyTitle")}
            action={canManage ? <button type="button" className={styles.btnPrimary} onClick={() => { setNameInvalid(false); setCreateOpen(true); }}><MIcon name="add" size={14} />{t("SnapshotsTab.createSnapshot")}</button> : undefined} />
        ) : (
          <div ref={fit.ref} className={styles.tableFit}>
          <DataTable
            table={snapshotTable}
            fit={fit}
            className={styles.table}
            renderRow={(row) => (
              <SnapshotRow
                key={row.id}
                row={row}
                snap={row.original}
                busy={busy}
                isAdmin={isAdmin}
                canManage={canManage}
                onRollback={handleRollback}
                onDelete={handleDeleteSnap}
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
          title={t("SnapshotsTab.createSnapshotTitle")}
          description={t("SnapshotsTab.createSnapshotDesc")}
          actions={
            <>
              <button type="button" className={styles.btnSecondary} onClick={closeCreate}>
                {t("SnapshotsTab.cancel")}
              </button>
              <button type="submit" className={styles.btnPrimary} disabled={busy}>
                {busy ? t("SnapshotsTab.creating") : t("SnapshotsTab.create")}
              </button>
            </>
          }
        >
          <div className={`${styles.field} ${nameInvalid ? styles.fieldInvalid : ""}`}>
            <label htmlFor="snap-name">{t("SnapshotsTab.nameLabel")}</label>
            <input
              id="snap-name"
              ref={snapnameRef}
              type="text"
              maxLength={SNAPSHOT_NAME_MAX_LENGTH}
              placeholder="snap-2026-07-04"
              aria-invalid={nameInvalid}
              aria-describedby="snap-name-hint"
              value={snapname}
              onChange={(e) => { setSnapname(e.target.value); setNameInvalid(false); }}
            />
            <p id="snap-name-hint" className={styles.fieldHint}>{t("SnapshotsTab.nameHint")}</p>
            {nameInvalid && (
              <p className={styles.fieldHint} role="alert">{t("SnapshotsTab.nameInvalid")}</p>
            )}
          </div>
          <div className={styles.field}>
            <label htmlFor="snap-desc">{t("SnapshotsTab.descLabel")}</label>
            <textarea
              id="snap-desc"
              rows={3}
              maxLength={DESCRIPTION_MAX_LENGTH}
              placeholder={t("SnapshotsTab.descPlaceholder")}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </div>
        </Modal>
      )}

    </div>
  );
}
