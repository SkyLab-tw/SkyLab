import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./QuotasSection.module.scss";
import MIcon from "../../../components/MIcon";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import StatusBadge from "../../../components/StatusBadge/StatusBadge";
import DataTable from "../../../components/DataTable/DataTable";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import { baseFeatures } from "../../../components/DataTable/features";
import useTableFit from "../../../hooks/useTableFit";
import { QuotasService } from "../../../services/quotas";
import { useAiModelLimitsQuery, useQuotaCacheUpdater } from "../../../queries/quotas";
import { useToast } from "../../../hooks/useToast";
import { useLoadError, useLoadFailureMessage } from "../../../hooks/useQueryLoadState";

/**
 * AI 模型每人上限（資源政策頁的「AI API」區塊，帳號額度下方）。
 * 清單以 LiteLLM 的模型為主合併後台設定；API 回的是生效值（沒設定的模型已由後端給 20）。
 * 整批儲存（PUT 整批取代）：每一列都送，空白送 null = 不限；勾「下線」＝送 0（後端的下線：停止接受新請求，
 * 已在排隊或處理中的會跑完）。上限欄只管數字（最少 1），下線另用勾選框，不再靠「填 0」這種要看說明才知道的寫法。
 * 數字 N 是每人每分鐘次數，後端換算成每次扣 20 ÷ N 點，帳號每分鐘點數用完就擋。
 * 容量：上線模型為 null 表示不限速（models.json 的 litellm.rpm: false）。
 */

const EMPTY = Object.freeze([]);
/* 手動新增的模型預填的每人每分鐘次數，與後端沒設定時的預設（quota_policy.AI_MODEL_DEFAULT_USER_RPM）相同 */
const DEFAULT_USER_RPM = 20;

/* 表單只存可編輯的欄位；上線狀態與容量是唯讀的，表格改從最新的查詢結果取，
   免得模型上線或容量變了、但上限沒變時，effect 不重設表單，畫面還顯示舊狀態 */
function toForm(rows) {
  return rows.map((row) => ({
    model: row.model,
    offline: row.user_rpm === 0,
    user_rpm: row.user_rpm == null || row.user_rpm === 0 ? "" : String(row.user_rpm),
  }));
}

/** 送出的 body：每一列都送（沒送的列會被刪掉、回到預設 20）；下線 = 0、空白 = null（不限）；模型名稱不分大小寫 */
export function buildModelLimitsBody(form) {
  return form.map((row) => {
    if (row.offline) return { model: row.model, user_rpm: 0 };
    const value = String(row.user_rpm).trim();
    return { model: row.model, user_rpm: value === "" ? null : Number(value) };
  });
}

/* 勾了下線時上限欄的數字不算數（取消勾選時還原給使用者），比對修改只看「下線」 */
function formKey(form) {
  return form.map((row) => `${row.model}=${row.offline ? "offline" : row.user_rpm}`).join("|");
}

/* 這一列還不能存的原因（顯示在模型名稱下，接到上限欄的 aria-describedby）：
   上限小於 1。0 在後端是下線，要下線請勾「下線」，數字欄不收 0；空白＝不限，可以存 */
function rowProblem(row) {
  if (row.offline || String(row.user_rpm).trim() === "") return null;
  return Number(row.user_rpm) < 1 ? "aiModelLimitMin" : null;
}

/* 容量：有數字顯示數字；上線但沒有數字＝不限速（models.json 的 litellm.rpm: false）；模型服務沒提供＝null */
function capacityText(row, t) {
  if (row.capacity_rpm != null) return String(row.capacity_rpm);
  return row.online ? t("QuotasTab.aiCapacityUnlimited") : null;
}

/* ── 窄版收欄（useTableFit，樣式規範表格規則二、四） ──
   表格區不夠寬時先收容量、再收狀態，都改畫在模型名稱底下；每人上限是要填的欄、操作是最後一欄，永遠在。
   欄寬只寫在這裡：模型欄放得下「qwen3-coder-30b」這類名稱，更長的名稱與「最少 1」提示換行；
   容量欄放得下表頭「模型容量（每分鐘）」；上限欄放得下 96px 輸入框＋「下線」勾選（英文「Offline」也同一行）；
   狀態欄放得下一個狀態徽章（英文「Not online yet」）；操作欄放一顆 32px 圖示鈕加左右內距（16＋24）。
   全部 762px：1366 筆電（約 900px）不用收；1440 開著 AI 助手（約 520px）收掉容量、狀態剩 462px；
   再窄（手機）收到底仍放不下就改成卡片：第一行模型名稱＋狀態徽章，下一行整行是上限欄
   （欄名、數字欄與「下線」勾選，照樣可以直接改）；容量點卡片展開；還沒存的新模型多一顆移除鈕在卡片底部。
   加入、移除模型會增減整列：欄寬由這裡固定（colgroup＋fixed layout），不跟著內容跳 */
const MODEL_FIT_COLUMNS = Object.freeze([
  { id: "model", width: 170 },
  { id: "capacity_rpm", width: 150, fold: 1 },
  { id: "user_rpm", width: 220 },
  { id: "status", width: 150, fold: 2 },
  { id: "actions", width: 72 },
]);

/** 表頭文字（header 是元件，可以直接用 hook） */
function ColTitle({ name }) {
  const { t } = useTranslation("system");
  return t(`QuotasTab.${name}`);
}

/* 容量由 models.json 設定、此處唯讀：說明寫在欄名下（不放滑過才出現的 title，觸控看不到）；
   沒填與 false 的意思寫在表格下方的提示 */
function CapacityTitle() {
  const { t } = useTranslation("system");
  return (
    <>
      {t("QuotasTab.colAiCapacity")}
      <span className={styles.thSub}>{t("QuotasTab.colAiCapacityHint")}</span>
    </>
  );
}

function CapacityCell({ row }) {
  const { t } = useTranslation("system");
  return capacityText(row, t) ?? "—";
}

/* 狀態一列一個：下線 > 模型服務還沒提供 > 上線中；狀態欄收起時改畫在模型名稱底下 */
function StatusContent({ row }) {
  const { t } = useTranslation("system");
  if (row.offline) return <StatusBadge tone="danger">{t("QuotasTab.aiModelOffline")}</StatusBadge>;
  if (!row.online) return <StatusBadge tone="muted">{t("QuotasTab.aiModelNotServed")}</StatusBadge>;
  return <StatusBadge tone="success">{t("QuotasTab.aiModelOnline")}</StatusBadge>;
}

/* 操作欄：只有還沒存的新模型能移除（已存的模型清空上限＝改回不限，由儲存處理） */
function RowActions({ row, table }) {
  const { t } = useTranslation("system");
  if (!row.isNew) return null;
  return (
    <button
      type="button"
      className={styles.btnIcon}
      aria-label={t("QuotasTab.aiModelRemoveNewAria", { model: row.model })}
      title={t("QuotasTab.aiModelRemoveNew")}
      /* 處理函式在點擊當下才從 table meta 取，拿到的一定是區段最新的那一份 */
      onClick={() => table.options.meta.removeNewRow(row.model)}
    >
      <MIcon name="close" size={16} />
    </button>
  );
}

/* 模型欄：名稱，接著是收起的容量、這一列還不能存的原因（第一欄一定看得到）、收起的狀態。
   卡片上名稱與狀態徽章排第一行（徽章靠右），容量不寫（在展開區） */
function ModelCell({ row }) {
  const { t } = useTranslation("system");
  const fit = useTableFitContext();
  const capacity = capacityText(row, t);
  if (fit.cards) {
    return (
      <>
        <span className={styles.cardHead}>
          <span>{row.model}</span>
          <StatusContent row={row} />
        </span>
        {row.problem && (
          <span id={row.hintId} className={styles.rowHint}>
            {t(`QuotasTab.${row.problem}`)}
          </span>
        )}
      </>
    );
  }
  return (
    <>
      {row.model}
      {fit.isFolded("capacity_rpm") && capacity != null && (
        <span className={styles.foldedLine}>
          {t("QuotasTab.colAiCapacity")} {capacity}
        </span>
      )}
      {row.problem && (
        <span id={row.hintId} className={styles.rowHint}>
          {t(`QuotasTab.${row.problem}`)}
        </span>
      )}
      {fit.isFolded("status") && (
        <span className={styles.foldedStatus}>
          <StatusContent row={row} />
        </span>
      )}
    </>
  );
}

/* 上限欄：數字（最少 1，空白＝不限）＋「下線」勾選；勾了下線數字欄停用、清空顯示，取消勾選時數字還原
   （同配額表單的「無限制」勾選）。都是按儲存才生效，所以用勾選框、不用 Switch。
   卡片上沒有表頭，欄名寫在數字欄上一行 */
function LimitCell({ row, table }) {
  const { t } = useTranslation("system");
  const fit = useTableFitContext();
  return (
    <div className={styles.limitCell}>
      {fit.cards && <span className={styles.limitLabel}>{t("QuotasTab.colAiUserRpm")}</span>}
      <div className={`${styles.field} ${styles.limitField}`}>
        <input
          ref={(el) => table.options.meta.registerInput(row.model, el)}
          type="number"
          min={1}
          max={1000}
          aria-label={t("QuotasTab.aiUserRpmAria", { model: row.model })}
          aria-describedby={row.problem ? row.hintId : undefined}
          /* 下線時數字不算數 */
          placeholder={row.offline ? "" : t("QuotasTab.aiUserRpmUnlimited")}
          value={row.offline ? "" : row.user_rpm}
          disabled={row.offline}
          onChange={(e) => table.options.meta.setLimit(row.model, e.target.value)}
        />
      </div>
      <label className={styles.offlineToggle}>
        <input
          type="checkbox"
          checked={row.offline}
          aria-label={t("QuotasTab.aiModelOfflineAria", { model: row.model })}
          onChange={(e) => table.options.meta.setOffline(row.model, e.target.checked)}
        />
        {t("QuotasTab.aiModelOfflineToggle")}
      </label>
    </div>
  );
}

const columnHelper = createColumnHelper();

/* 欄位定義放模組層級：FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會整格重新掛載。
   欄寬與收合順序在 MODEL_FIT_COLUMNS（id 要對得上） */
const modelColumns = columnHelper.columns([
  columnHelper.accessor("model", {
    header: () => <ColTitle name="colAiModel" />,
    cell: ({ row }) => <ModelCell row={row.original} />,
    meta: { tdClassName: styles.modelCell },
  }),
  columnHelper.accessor("capacity_rpm", {
    header: () => <CapacityTitle />,
    cell: ({ row }) => <CapacityCell row={row.original} />,
    meta: { tdClassName: styles.numCell },
  }),
  columnHelper.accessor("user_rpm", {
    header: () => <ColTitle name="colAiUserRpm" />,
    cell: ({ row, table }) => <LimitCell row={row.original} table={table} />,
    /* 卡片上佔一整行（table-cards 的 data-card-part="row"），不擠在右上角 */
    meta: { tdProps: { "data-card-part": "row" } },
  }),
  columnHelper.display({
    id: "status",
    header: () => <ColTitle name="colAiStatus" />,
    cell: ({ row }) => <StatusContent row={row.original} />,
  }),
  columnHelper.display({
    id: "actions",
    header: () => <ColTitle name="colActions" />,
    cell: ({ row, table }) => <RowActions row={row.original} table={table} />,
    meta: { align: "end" },
  }),
]);

const modelRowProps = (row) => ({ "data-model": row.original.model });

/* 卡片點開後列出的項目：容量（表頭帶說明小字，展開區只寫欄名） */
function modelCardDetails(t) {
  return [
    {
      id: "capacity",
      label: t("QuotasTab.colAiCapacity"),
      render: ({ row }) => capacityText(row.original, t) ?? "—",
    },
  ];
}

/* onDirtyChange：有未儲存的修改時回報給資源政策頁，由頁面統一攔跳離（一頁一個守衛） */
export default function AiModelLimitsSection({ onDirtyChange }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const query = useAiModelLimitsQuery();
  const cache = useQuotaCacheUpdater();
  const rows = query.data ?? null;
  /* 從沒載到就失敗：卡片內顯示錯誤＋重試；已有資料時背景重抓失敗，表格照舊、用提示告知 */
  const { error: loadError, retry: retryLoad } = useLoadError(query);
  const hasData = rows !== null;
  const loadFailedMessage = useLoadFailureMessage(query, t("Error.generic", { ns: "common" }));
  useEffect(() => {
    if (loadFailedMessage && hasData) toast.error(loadFailedMessage);
  }, [loadFailedMessage, hasData, toast]);

  /* 其他區塊存檔會讓配額查詢整批重抓：資料真的變了才重設表單，未儲存的輸入不被洗掉 */
  const baseline = useMemo(() => toForm(rows ?? EMPTY), [rows]);
  const baselineKey = formKey(baseline);
  const [form, setForm] = useState(baseline);
  const [newModel, setNewModel] = useState("");
  const [saving, setSaving] = useState(false);
  useEffect(() => setForm(baseline), [baselineKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const dirty = formKey(form) !== baselineKey;
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  /* 有列還不能存（見 rowProblem）就不給存，原因寫在那一列；還沒存的新模型可以單獨移除 */
  const savedModels = useMemo(() => new Set(baseline.map((row) => row.model)), [baseline]);
  /* 唯讀的上線狀態與容量依模型名稱從最新查詢結果取；手動新增、還沒存的模型沒有查詢結果，
     預設為尚未上線、容量未知 */
  const readOnlyByModel = useMemo(
    () => new Map((rows ?? EMPTY).map((row) => [row.model, row])),
    [rows],
  );
  /* 表格的列：表單值＋最新的唯讀資料＋是否為還沒存的新模型、還不能存的原因與提示 id
     （儲存格要用的狀態都放進 data，資料一變就重畫） */
  const tableRows = useMemo(
    () => form.map((row, index) => {
      const readOnly = readOnlyByModel.get(row.model);
      const tableRow = {
        ...row,
        capacity_rpm: readOnly?.capacity_rpm ?? null,
        online: readOnly?.online ?? false,
        isNew: !savedModels.has(row.model),
        hintId: `ai-model-hint-${index}`,
      };
      return { ...tableRow, problem: rowProblem(tableRow) };
    }),
    [form, readOnlyByModel, savedModels],
  );
  const hasProblemRow = tableRows.some((row) => row.problem);

  /* 加入後游標直接到新列的上限欄 */
  const newModelInput = useRef(null);
  const limitInputs = useRef(new Map());
  const focusModelRef = useRef(null);
  useEffect(() => {
    const model = focusModelRef.current;
    if (model == null) return;
    focusModelRef.current = null;
    limitInputs.current.get(model)?.focus();
  }, [form]);

  const trimmedNew = newModel.trim();
  const newModelValid =
    trimmedNew !== "" &&
    !/\s/.test(trimmedNew) &&
    !form.some((row) => row.model.toLowerCase() === trimmedNew.toLowerCase());

  const updateRow = (model, patch) =>
    setForm((prev) => prev.map((row) => (row.model === model ? { ...row, ...patch } : row)));
  const setLimit = (model, value) => updateRow(model, { user_rpm: value });
  const setOffline = (model, offline) => updateRow(model, { offline });

  const addModel = () => {
    if (!newModelValid) return;
    setForm((prev) => [
      ...prev,
      { model: trimmedNew, offline: false, user_rpm: String(DEFAULT_USER_RPM) },
    ]);
    focusModelRef.current = trimmedNew;
    setNewModel("");
  };

  const removeNewRow = (model) => {
    setForm((prev) => prev.filter((row) => row.model !== model));
    /* 移掉的那列帶著焦點：交回新增欄，鍵盤使用者不會掉到頁首 */
    newModelInput.current?.focus();
  };

  const registerInput = (model, el) => {
    if (el) limitInputs.current.set(model, el);
    else limitInputs.current.delete(model);
  };

  const table = useTable({
    features: baseFeatures,
    columns: modelColumns,
    data: tableRows,
    getRowId: (row) => row.model,
    meta: { setLimit, setOffline, removeNewRow, registerInput },
  });
  const fit = useTableFit(MODEL_FIT_COLUMNS);

  const handleSave = async () => {
    setSaving(true);
    try {
      cache.setAiModelLimits(await QuotasService.updateAiModelLimits(buildModelLimitsBody(form)));
      toast.success(t("QuotasTab.toastAiModelLimitsUpdated"));
    } catch (e) {
      /* 422 等錯誤：顯示訊息，輸入保留 */
      toast.error(e?.message ?? t("QuotasTab.toastUpdateFailed"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className={styles.card} data-guide="governance-ai-model-limits">
      <header className={styles.cardHeader}>
        <div className={styles.cardHeading}>
          <span className={styles.cardTitle}>{t("QuotasTab.aiModelLimitsTitle")}</span>
          <p className={styles.cardSubtitle}>{t("QuotasTab.aiModelLimitsDesc")}</p>
        </div>
      </header>

      {/* 還沒有資料（載入中、載入失敗）時只放狀態，說明、新增欄與儲存列等有表格再出現 */}
      <div className={styles.cardBody}>
        {!hasData ? (
          loadError ? <ErrorState onRetry={() => retryLoad()} /> : <LoadingState />
        ) : form.length === 0 ? (
          <EmptyState icon="smart_toy" title={t("QuotasTab.aiModelLimitsEmpty")} />
        ) : (
          <div ref={fit.ref} className={styles.tableScroll}>
            <DataTable
              table={table}
              fit={fit}
              className={styles.fitTable}
              rowProps={modelRowProps}
              cardDetails={modelCardDetails(t)}
            />
          </div>
        )}

        {hasData && <p className={styles.hint}>{t("QuotasTab.aiModelLimitsHint")}</p>}

        {/* 「加入」緊貼在輸入框右邊、同一列（放進兩欄格線時會被分到另一欄、撐成整列高）；
            不套兩欄格線：開著 AI 助手時卡片窄，半欄只剩 160px，改成限最大寬、窄時撐滿 */}
        {hasData && (
          <div className={`${styles.field} ${styles.addModelField}`}>
            <label htmlFor="ai-model-new">{t("QuotasTab.aiModelAddLabel")}</label>
            <div className={styles.inputWithAction}>
              <input
                ref={newModelInput}
                id="ai-model-new"
                value={newModel}
                maxLength={100}
                placeholder={t("QuotasTab.aiModelAddPlaceholder")}
                onChange={(e) => setNewModel(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addModel();
                  }
                }}
              />
              <button
                type="button"
                className={styles.btnSecondary}
                disabled={!newModelValid}
                onClick={addModel}
              >
                <MIcon name="add" size={16} />
                {t("QuotasTab.aiModelAdd")}
              </button>
            </div>
          </div>
        )}

        {hasData && (
          <div className={styles.cardActions}>
            {dirty && (
              <button
                type="button"
                className={styles.btnSecondary}
                disabled={saving}
                onClick={() => setForm(baseline)}
              >
                {t("QuotasTab.restore")}
              </button>
            )}
            <button
              type="button"
              className={styles.btnPrimary}
              disabled={!dirty || saving || hasProblemRow}
              onClick={handleSave}
            >
              {saving ? t("QuotasTab.saving") : t("QuotasTab.save")}
            </button>
          </div>
        )}
      </div>
    </section>
  );
}
