import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./QuotasSection.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import DataTable, { DataTableCells } from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import useTableFit from "../../../hooks/useTableFit";
import LoadingState from "../../../components/LoadingState/LoadingState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { QuotasService } from "../../../services/quotas";
import { useGlobalQuotaQuery, useQuotaCacheUpdater, useQuotasQuery } from "../../../queries/quotas";
import { useAllUsersQuery } from "../../../queries/users";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { useLoadError, useLoadFailureMessage, useQueryView } from "../../../hooks/useQueryLoadState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import useOutsideClick from "../../../hooks/useOutsideClick";
import { isAdminUser } from "../../../utils/roles";
import GlobalQuotaFormCard from "./GlobalQuotaFormCard";
import LimitField from "../../../components/LimitField/LimitField";
import { changedFields, normNumbers, pickNumbers } from "./quotaForm";

/**
 * 配額（資源政策頁的「配額」區塊）：全域預設的資源上限 + 個別使用者覆寫。
 * 2026-09 曾短暫併入「系統設定」的分頁，同月隨系統設定拆分回到獨立的 /quotas；
 * 2026-10 與治理合併成「資源政策」一頁（/quotas 導向 /governance），這裡只輸出區段。
 * AI API 的帳號額度也存在全域預設裡，但畫在「AI API」區塊（AiQuotaCard），不在這裡。
 */

const FIELD_KEYS = ["max_cpu_cores", "max_memory_mb", "max_disk_gb", "max_instances"];

const PICKER_MAX_ROWS = 50;

const EMPTY = Object.freeze([]);


/** 上限顯示：0 = 無限制。 */
function fmtLimit(value, t, unit = "") {
  if (Number(value) === 0) return t("QuotasTab.unlimited");
  return unit ? `${value} ${unit}` : String(value);
}

function useNumberFields() {
  const { t } = useTranslation("system");
  // fallback：取消「無限制」勾選時回填的預設值；0 = 無限制
  return [
    { key: "max_cpu_cores", label: t("QuotasTab.fieldCpuCores"), min: 1, max: 256, fallback: 8 },
    { key: "max_memory_mb", label: t("QuotasTab.fieldMemoryMb"), min: 256, max: 1048576, fallback: 16384 },
    { key: "max_disk_gb", label: t("QuotasTab.fieldDiskGb"), min: 1, max: 65536, fallback: 100 },
    { key: "max_instances", label: t("QuotasTab.fieldInstances"), min: 1, max: 100, fallback: 5 },
  ];
}

function formatUser(user) {
  return user?.full_name ? `${user.full_name}（${user.email}）` : (user?.email ?? "");
}

/* ── 可搜尋的使用者選擇欄位 ───────────────────────────────────────────── */
function UserPicker({ users, loading, value, onChange, truncated = false, loaded, total }) {
  const { t } = useTranslation("system");
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const list = useDialogPresence(open, 130);
  const wrapRef = useRef(null);

  const selected = users.find((u) => u.id === value) ?? null;

  const close = useCallback(() => setOpen(false), []);
  useOutsideClick(wrapRef, null, close);

  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    const hit = q
      ? users.filter(
          (u) =>
            (u.email ?? "").toLowerCase().includes(q) ||
            (u.full_name ?? "").toLowerCase().includes(q),
        )
      : users;
    return hit.slice(0, PICKER_MAX_ROWS);
  }, [users, query]);

  const handlePick = (user) => {
    onChange(user.id);
    setQuery("");
    setOpen(false);
  };

  return (
    <div className={styles.field} ref={wrapRef}>
      <label htmlFor="quota-user">{t("QuotasTab.userLabel")}</label>
      <div className={styles.picker}>
        <input
          id="quota-user"
          autoComplete="off"
          value={query || (selected ? formatUser(selected) : "")}
          placeholder={loading ? t("QuotasTab.loadingUsers") : t("QuotasTab.userSearchPlaceholder")}
          onFocus={() => setOpen(true)}
          onChange={(e) => {
            setQuery(e.target.value);
            setOpen(true);
            if (value) onChange("");
          }}
        />
        {list.open && (
          <ul className={`${styles.pickerList} ${list.closing ? styles.pickerListOut : ""}`}>
            {matches.length === 0 ? (
              <li className={styles.pickerEmpty}>
                {loading ? t("QuotasTab.loading") : t("QuotasTab.noMatchingUsers")}
              </li>
            ) : (
              matches.map((user) => (
                <li key={user.id}>
                  <button
                    type="button"
                    className={styles.pickerItem}
                    onClick={() => handlePick(user)}
                  >
                    <span className={styles.pickerPrimary}>{user.email}</span>
                    {user.full_name && (
                      <span className={styles.pickerSecondary}>{user.full_name}</span>
                    )}
                  </button>
                </li>
              ))
            )}
          </ul>
        )}
      </div>
      {/* 帳號超過單次載入上限時固定說明：挑不到的帳號不在已載入清單裡，
          不要讓管理員以為搜尋不到就代表帳號不存在 */}
      {truncated && (
        <p className={styles.hint}>
          {t("users.listAllTruncated", { ns: "services", loaded, total })}
        </p>
      )}
    </div>
  );
}

/* ── 新增／編輯個人覆寫 ───────────────────────────────────────────────── */
function QuotaDialog({ mode, quota, candidates, loadingUsers, usersTruncated = false, usersLoaded, usersTotal, defaults, defaultsError = null, onRetryDefaults, closing = false, onClose, onSaved }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const NUMBER_FIELDS = useNumberFields();
  const isEdit = mode === "edit";
  /* 新增時預設值就是全域配額：還沒拿到（載入中或失敗）就不能用 0（＝不限）當預設填表單，
     也不能送出——上層會停用新增鈕，這裡再把關一次，萬一對話框先開了、預設後來才到，
     欄位也要等預設到位才出現 */
  const defaultsMissing = !isEdit && !defaults;
  const baseline = useMemo(
    () => pickNumbers(isEdit ? quota : defaults, FIELD_KEYS),
    [isEdit, quota, defaults],
  );
  const [userId, setUserId] = useState("");
  const [form, setForm] = useState(baseline);
  const [saving, setSaving] = useState(false);
  const hadDefaultsRef = useRef(Boolean(defaults));
  useEffect(() => {
    if (isEdit || hadDefaultsRef.current || !defaults) return;
    hadDefaultsRef.current = true;
    setForm(pickNumbers(defaults, FIELD_KEYS));
  }, [isEdit, defaults]);

  const setField = (key, value) => setForm((prev) => ({ ...prev, [key]: value }));

  const handleSave = async () => {
    if (defaultsMissing) return;
    setSaving(true);
    try {
      if (isEdit) {
        const patch = changedFields(normNumbers(form, baseline, FIELD_KEYS), baseline, FIELD_KEYS);
        if (Object.keys(patch).length === 0) {
          onClose();
          return;
        }
        await QuotasService.update(quota.id, patch);
        toast.success(t("QuotasTab.toastUpdated"));
      } else {
        await QuotasService.create({
          user_id: userId,
          ...normNumbers(form, baseline, FIELD_KEYS),
        });
        toast.success(t("QuotasTab.toastCreated"));
      }
      onSaved();
    } catch (e) {
      toast.error(e?.message ?? (isEdit ? t("QuotasTab.toastUpdateFailed") : t("QuotasTab.toastCreateFailed")));
    } finally {
      setSaving(false);
    }
  };

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；儲存中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      closing={closing}
      onClose={onClose}
      busy={saving}
      closeButton
      size="md"
      title={isEdit ? t("QuotasTab.editQuota") : t("QuotasTab.addQuota")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} disabled={saving} onClick={onClose}>
            {t("QuotasTab.cancel")}
          </button>
          <button
            type="button"
            className={styles.btnPrimary}
            disabled={saving || defaultsMissing || (!isEdit && !userId)}
            onClick={handleSave}
          >
            {saving ? t("QuotasTab.saving") : isEdit ? t("QuotasTab.save") : t("QuotasTab.create")}
          </button>
        </>
      }
    >
      {defaultsMissing ? (
        defaultsError ? <ErrorState onRetry={onRetryDefaults} /> : <LoadingState />
      ) : (
        <>
          {isEdit ? (
            <div className={styles.field}>
              <label htmlFor="quota-target">{t("QuotasTab.userLabel")}</label>
              <input id="quota-target" value={quota.user_email ?? quota.user_id} disabled />
            </div>
          ) : (
            <UserPicker
              users={candidates}
              loading={loadingUsers}
              value={userId}
              onChange={setUserId}
              truncated={usersTruncated}
              loaded={usersLoaded}
              total={usersTotal}
            />
          )}

          <div className={styles.formGrid}>
            {NUMBER_FIELDS.map((field) => (
              <LimitField
                key={field.key}
                idPrefix="quota"
                field={field}
                value={form[field.key]}
                onChange={(value) => setField(field.key, value)}
              />
            ))}
          </div>

          {!isEdit && (
            <p className={styles.hint}>
              {t("QuotasTab.createHint")}
            </p>
          )}
        </>
      )}
    </Modal>
  );
}

/* ── 全域預設配額卡片（資源上限） ───────────────────────────────────────── */
function GlobalLimitsCard({ onDirtyChange }) {
  const { t } = useTranslation("system");
  const NUMBER_FIELDS = useNumberFields();
  return (
    <GlobalQuotaFormCard
      keys={FIELD_KEYS}
      title={t("QuotasTab.globalQuotaTitle")}
      desc={t("QuotasTab.globalQuotaDesc")}
      guideProps={{ "data-guide": "governance-quota-global" }}
      savedToast={t("QuotasTab.toastGlobalUpdated")}
      showUpdatedAt
      onDirtyChange={onDirtyChange}
      renderFields={(form, setField) => (
        <div className={styles.formGrid}>
          {NUMBER_FIELDS.map((field) => (
            <LimitField
              key={field.key}
              idPrefix="global"
              field={field}
              value={form[field.key]}
              onChange={(value) => setField(field.key, value)}
            />
          ))}
        </div>
      )}
    />
  );
}

/* ── 個人覆寫清單 ─────────────────────────────────────────────────────── */

/** 表頭文字（header 是元件，可以直接用 hook） */
function ColTitle({ name }) {
  const { t } = useTranslation("system");
  return t(`QuotasTab.${name}`);
}

function LimitCell({ value }) {
  const { t } = useTranslation("system");
  return fmtLimit(value, t);
}

/* ── 窄版收欄（useTableFit，樣式規範表格規則二、四） ──
   表格區不夠寬時依序收磁碟、記憶體、台數、CPU，收起的上限改畫在對象底下一行；對象與操作永遠在。
   欄寬只寫在這裡：對象放得下 student01@campus.edu.tw 這類信箱，更長的換行；數字欄放得下表頭
   （英文「Memory (MB)」「Instances」）與「無限制」；操作欄放兩顆 32px 圖示鈕加左右內距（16＋24）。
   全部 764px：1366 筆電不用收；1440 開著 AI 助手（約 550px）收掉磁碟、記憶體剩 532px；
   再窄（手機）收到底仍放不下就改成卡片：信箱、一行「CPU · 記憶體」，編輯、刪除兩顆在卡片底部；
   磁碟與台數點卡片展開（QUOTA_CARD_DETAILS） */
const QUOTA_FIT_COLUMNS = Object.freeze([
  { id: "user_email", width: 220 },
  { id: "max_cpu_cores", width: 96, fold: 4 },
  { id: "max_memory_mb", width: 120, fold: 2 },
  { id: "max_disk_gb", width: 112, fold: 1 },
  { id: "max_instances", width: 104, fold: 3 },
  { id: "actions", width: 112 },
]);

/* 收起時畫在對象底下的上限，照欄位順序；標題跟表頭同一個字 */
const LIMIT_FOLDS = Object.freeze([
  { id: "max_cpu_cores", title: () => "CPU" },
  { id: "max_memory_mb", title: (t) => t("QuotasTab.fieldMemoryMb") },
  { id: "max_disk_gb", title: (t) => t("QuotasTab.fieldDiskGb") },
  { id: "max_instances", title: (t) => t("QuotasTab.colInstanceCount") },
]);

/* 卡片上只寫 CPU 與記憶體（最常調的兩項），磁碟與台數在卡片展開區 */
const CARD_LIMIT_IDS = Object.freeze(["max_cpu_cores", "max_memory_mb"]);
const QUOTA_CARD_DETAILS = Object.freeze(["max_disk_gb", "max_instances"]);

/* 對象欄：信箱，接著是窄版收起的上限（「記憶體 (MB) 32768 · 磁碟 (GB) 200」）；卡片上只接 CPU 與記憶體 */
function TargetCell({ quota }) {
  const { t } = useTranslation("system");
  const fit = useTableFitContext();
  const folded = LIMIT_FOLDS.filter(({ id }) => (fit.cards ? CARD_LIMIT_IDS.includes(id) : fit.isFolded(id)));
  return (
    <>
      {quota.user_email ?? "—"}
      {folded.length > 0 && (
        <span className={styles.foldedLine}>
          {/* 每段「欄名 值」不從中間斷開，放不下時整段換行；「·」黏在前一段尾巴，不會落到行首 */}
          {folded.map(({ id, title }, index) => (
            <Fragment key={id}>
              {index > 0 && " · "}
              <span className={styles.foldedChunk}>{`${title(t)} ${fmtLimit(quota[id], t)}`}</span>
            </Fragment>
          ))}
        </span>
      )}
    </>
  );
}

/** 編輯／刪除；處理函式在點擊當下才從 table meta 取，拿到的一定是區段最新的那一份 */
function QuotaRowActions({ quota, deleting, table }) {
  const { t } = useTranslation("system");
  return (
    <div className={styles.rowActions}>
      <button
        type="button"
        className={styles.btnIcon}
        onClick={() => table.options.meta.onEdit(quota)}
        title={t("QuotasTab.editQuotaTitle")}
        aria-label={t("QuotasTab.editQuotaTitle")}
      >
        <MIcon name="edit" size={16} />
      </button>
      <button
        type="button"
        className={styles.btnIconDanger}
        disabled={deleting}
        onClick={() => table.options.meta.onDelete(quota)}
        title={t("QuotasTab.deleteQuotaTitle")}
        aria-label={t("QuotasTab.deleteQuotaTitle")}
      >
        <MIcon name="delete" size={16} />
      </button>
    </div>
  );
}

const columnHelper = createColumnHelper();

/* 欄位定義放模組層級：FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會整格重新掛載；
   欄寬與收合順序在 QUOTA_FIT_COLUMNS（id 要對得上） */
const quotaColumns = columnHelper.columns([
  columnHelper.accessor("user_email", {
    header: () => <ColTitle name="colTarget" />,
    cell: ({ row }) => <TargetCell quota={row.original} />,
    meta: { tdClassName: styles.targetCell },
  }),
  columnHelper.accessor("max_cpu_cores", {
    header: "CPU",
    cell: ({ row }) => <LimitCell value={row.original.max_cpu_cores} />,
    meta: { tdClassName: styles.numCell },
  }),
  columnHelper.accessor("max_memory_mb", {
    header: () => <ColTitle name="fieldMemoryMb" />,
    cell: ({ row }) => <LimitCell value={row.original.max_memory_mb} />,
    meta: { tdClassName: styles.numCell },
  }),
  columnHelper.accessor("max_disk_gb", {
    header: () => <ColTitle name="fieldDiskGb" />,
    cell: ({ row }) => <LimitCell value={row.original.max_disk_gb} />,
    meta: { tdClassName: styles.numCell },
  }),
  columnHelper.accessor("max_instances", {
    header: () => <ColTitle name="colInstanceCount" />,
    cell: ({ row }) => <LimitCell value={row.original.max_instances} />,
    meta: { tdClassName: styles.numCell },
  }),
  columnHelper.display({
    id: "actions",
    header: () => <ColTitle name="colActions" />,
    /* 刪除中的那一列停用刪除鈕：deleting 是區段的狀態，經 rowState 傳進來（只改 table meta 不會讓儲存格重繪） */
    cell: ({ row, table, rowState }) => (
      <QuotaRowActions quota={row.original} deleting={rowState.deleting} table={table} />
    ),
    meta: { align: "end" },
  }),
]);

/* onDirtyChange：全域預設卡有未儲存的修改時回報給資源政策頁，由頁面統一攔跳離（一頁一個守衛）；
   個人覆寫走對話框，不在這裡算 */
export default function QuotasSection({ onDirtyChange }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  const [dialog, setDialog] = useState(null);
  const dialogPresence = useDialogPresence(dialog);
  const [deleting, setDeleting] = useState(null);

  /* 個人覆寫、全域預設與使用者清單走 TanStack Query；原本只在進頁與增刪改後重抓，不背景輪詢。
     增刪改後 invalidate 讓清單與全域設定一起重抓（全域卡片只在數值真的變了才重設表單） */
  const quotasQuery = useQuotasQuery();
  const globalQuery = useGlobalQuotaQuery();
  const usersQuery = useAllUsersQuery({ refetchInterval: false });
  const quotaCache = useQuotaCacheUpdater();
  /* 載入失敗：覆寫清單提示一次並改顯示空狀態（與原本相同）。
     從沒載到就失敗時看 useLoadError：重抓期間維持空狀態、不閃回載入中 */
  const quotasLoad = useLoadError(quotasQuery);
  const globalLoad = useLoadError(globalQuery);
  const quotas = quotasQuery.data ?? (quotasLoad.error ? EMPTY : null);
  const globalQuota = globalQuery.data ?? null;
  /* 新增個人配額的預設值來自全域配額：還沒載到（載入中或從沒載到就失敗）時停用新增鈕，
     免得對話框以 0（＝不限）當預設；載入失敗時全域卡片已有錯誤＋重試 */
  const canCreate = globalQuota != null;
  /* 提示依訊息字串觸發（useLoadFailureMessage）：同一串失敗（含切回視窗重抓又失敗）只提示一次，成功過再失敗才再提示。
     全域設定從沒載到就失敗時，兩張全域卡（資源上限、AI 帳號額度）各自顯示錯誤＋重試，不另外提示；
     已有資料時背景重抓失敗，卡片照舊，由這裡提示一次（兩張卡共用同一份查詢，不各發一次） */
  const quotasFailedMessage = useLoadFailureMessage(quotasQuery, t("Error.generic", { ns: "common" }));
  const globalFailedMessage = useLoadFailureMessage(globalQuery, t("Error.generic", { ns: "common" }));
  const loadFailedMessage = quotasFailedMessage ?? (globalQuota ? globalFailedMessage : null);
  useEffect(() => {
    if (loadFailedMessage) toast.error(loadFailedMessage);
  }, [loadFailedMessage, toast]);
  /* 使用者清單失敗也要提示：挑選器可能只剩舊資料或空清單。
     截斷（超過單次載入上限）不再算失敗：挑選器照常顯示已載入的帳號，
     並在 UserPicker 下固定說明只涵蓋已載入的帳號 */
  const usersFailedMessage = useLoadFailureMessage(usersQuery, t("Error.generic", { ns: "common" }));
  useEffect(() => {
    if (usersFailedMessage) toast.error(usersFailedMessage);
  }, [usersFailedMessage, toast]);
  const users = usersQuery.data?.data ?? EMPTY;
  const usersTruncated = usersQuery.data?.truncated === true;
  const usersTotal = typeof usersQuery.data?.count === "number" ? usersQuery.data.count : users.length;
  /* 首載失敗後切回視窗重抓時挑選器不閃回載入中（沒資料時 v5 每次重抓（切回視窗）都把 status 改回 pending、清掉 error） */
  const loadingUsers = useQueryView(usersQuery).loading;

  const candidates = useMemo(() => {
    const taken = new Set((quotas ?? []).map((q) => q.user_id));
    // 管理員不受配額限制，後端也不讓替管理員設個人配額
    return users.filter((u) => !taken.has(u.id) && !isAdminUser(u));
  }, [users, quotas]);

  const handleDelete = async (quota) => {
    const target = quota.user_email ?? quota.id;
    const ok = await confirm({
      title: t("QuotasTab.deleteQuotaTitle"),
      message: t("QuotasTab.deleteQuotaMessage", { target }),
      confirmText: t("QuotasTab.delete"),
      danger: true,
    });
    if (!ok) return;
    setDeleting(quota.id);
    try {
      await QuotasService.remove(quota.id);
      toast.success(t("QuotasTab.toastDeleted"));
      quotaCache.invalidate();
    } catch (e) {
      toast.error(e?.message ?? t("QuotasTab.toastDeleteFailed"));
    } finally {
      setDeleting(null);
    }
  };

  const table = useTable({
    features: baseFeatures,
    columns: quotaColumns,
    data: quotas ?? EMPTY,
    getRowId: (q) => String(q.id),
    meta: { onEdit: (quota) => setDialog({ mode: "edit", quota }), onDelete: handleDelete },
  });
  const fit = useTableFit(QUOTA_FIT_COLUMNS);

  return (
    <div className={styles.stack}>
      <GlobalLimitsCard onDirtyChange={onDirtyChange} />

      <section className={styles.card} data-guide="governance-quota-overrides">
        <header className={styles.cardHeader}>
          <div className={styles.cardHeading}>
            <span className={styles.cardTitle}>
              {t("QuotasTab.overridesTitle")}
            </span>
          </div>
          {/* 有覆寫才在卡片標題列放「新增」；沒有時空狀態那顆就是唯一入口，載入中也先不放 */}
          {quotas?.length > 0 && (
            <button
              type="button"
              className={styles.btnPrimary}
              disabled={!canCreate}
              onClick={() => setDialog({ mode: "create" })}
            >
              <MIcon name="add" size={16} />
              {t("QuotasTab.addQuota")}
            </button>
          )}
        </header>

        {quotas === null ? (
          <LoadingState />
        ) : quotas.length === 0 ? (
          <EmptyState icon="data_usage" title={t("QuotasTab.emptyNoOverrides")}
            action={<button type="button" className={styles.btnPrimary} disabled={!canCreate} onClick={() => setDialog({ mode: "create" })}><MIcon name="add" size={16} />{t("QuotasTab.addQuota")}</button>} />
        ) : (
          <div ref={fit.ref} className={`${styles.tableScroll} ${styles.tableInset}`}>
            <DataTable
              table={table}
              fit={fit}
              className={styles.fitTable}
              cardDetails={QUOTA_CARD_DETAILS}
              renderRow={(row) => (
                <tr key={row.id}>
                  <DataTableCells row={row} rowState={{ deleting: deleting === row.original.id }} />
                </tr>
              )}
            />
          </div>
        )}
      </section>

      {dialogPresence.open && (
        <QuotaDialog
          mode={dialogPresence.item.mode}
          quota={dialogPresence.item.quota}
          candidates={candidates}
          loadingUsers={loadingUsers}
          usersTruncated={usersTruncated}
          usersLoaded={users.length}
          usersTotal={usersTotal}
          defaults={globalQuota}
          defaultsError={globalLoad.error}
          onRetryDefaults={() => globalLoad.retry()}
          closing={dialogPresence.closing}
          onClose={() => setDialog(null)}
          onSaved={() => {
            setDialog(null);
            quotaCache.invalidate();
          }}
        />
      )}
    </div>
  );
}
