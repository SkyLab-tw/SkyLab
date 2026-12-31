import { useCallback, useEffect, useId, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./settings.module.scss";
import ErrorState from "../../../components/ErrorState/ErrorState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import { useLoadError, useLoadFailureMessage } from "../../../hooks/useQueryLoadState";
import { useToast } from "../../../hooks/useToast";
import { ProxmoxConfigService } from "../../../services/proxmoxConfig";
import { usePveConfigQuery, useProxmoxConfigCacheUpdater } from "../../../queries/proxmoxConfig";
import { useUnsavedChangesGuard } from "../../../contexts/UnsavedChangesContext";
import PageHeader from "../../../components/PageHeader/PageHeader";

/**
 * 資源排程（系統管理 → 資源排程）：跨叢集共用的放置／超配／排程開機參數，
 * 存在 proxmox_config singleton。2026-09 從「系統設定」的分頁拆成獨立頁面。
 */

/**
 * 這一頁管的欄位。PUT /proxmox-config 已改為**部分更新**（payload 沒帶
 * 的欄位後端維持現值），所以只送排程相關欄位即可——連線與叢集資源欄位
 * （host / user / storage / pool / gateway…）由「PVE 連線」的表單管理，
 * 不必再原樣回送。
 */
const UPDATE_KEYS = [
  "cpu_overcommit_ratio", "disk_overcommit_ratio", "memory_overcommit_ratio",
  "placement_reassignment_cost", "placement_peak_cpu_margin",
  "placement_peak_memory_margin", "placement_loadavg_warn_per_core",
  "placement_loadavg_max_per_core", "placement_loadavg_penalty_weight",
  "placement_disk_contention_warn_share", "placement_disk_contention_high_share",
  "placement_disk_penalty_weight",
  "placement_cpu_peak_warn_share", "placement_cpu_peak_high_share",
  "placement_memory_peak_warn_share", "placement_memory_peak_high_share",
  "placement_resource_weight_cpu", "placement_resource_weight_memory",
  "placement_resource_weight_disk",
  "scheduled_boot_batch_size", "scheduled_boot_batch_interval_seconds",
  "scheduled_boot_lead_time_minutes", "window_grace_period_minutes",
  "practice_session_hours", "practice_warning_minutes",
  "expiry_warning_hours",
];

function buildFormFromConfig(config) {
  const form = {};
  for (const key of UPDATE_KEYS) form[key] = config?.[key] ?? "";
  return form;
}

/* 各欄位的允許範圍，與後端 ProxmoxConfigUpdate 的 ge／le 一致：輸入框用來
   在送出前擋下、儲存前再檢查一次，超出範圍時要指得到是哪一欄 */
export const SCHEDULER_FIELD_LIMITS = Object.freeze({
  cpu_overcommit_ratio: { min: 1, max: 8 },
  disk_overcommit_ratio: { min: 1, max: 5 },
  memory_overcommit_ratio: { min: 1, max: 2 },
  placement_reassignment_cost: { min: 0, max: 5 },
  placement_peak_cpu_margin: { min: 1, max: 2 },
  placement_peak_memory_margin: { min: 1, max: 2 },
  placement_loadavg_warn_per_core: { min: 0, max: 4 },
  placement_loadavg_max_per_core: { min: 0.1, max: 8 },
  placement_loadavg_penalty_weight: { min: 0, max: 5 },
  placement_disk_contention_warn_share: { min: 0, max: 1.5 },
  placement_disk_contention_high_share: { min: 0.1, max: 2 },
  placement_disk_penalty_weight: { min: 0, max: 5 },
  placement_cpu_peak_warn_share: { min: 0, max: 2 },
  placement_cpu_peak_high_share: { min: 0.1, max: 3 },
  placement_memory_peak_warn_share: { min: 0, max: 2 },
  placement_memory_peak_high_share: { min: 0.1, max: 3 },
  placement_resource_weight_cpu: { min: 0, max: 10 },
  placement_resource_weight_memory: { min: 0, max: 10 },
  placement_resource_weight_disk: { min: 0, max: 10 },
  scheduled_boot_batch_size: { min: 1, max: 100, integer: true },
  scheduled_boot_batch_interval_seconds: { min: 0, max: 600, integer: true },
  scheduled_boot_lead_time_minutes: { min: 0, max: 120, integer: true },
  window_grace_period_minutes: { min: 0, max: 240, integer: true },
  practice_session_hours: { min: 1, max: 24, integer: true },
  practice_warning_minutes: { min: 1, max: 120, integer: true },
  expiry_warning_hours: { min: 1, max: 720, integer: true },
});

/* 只送與基準值不同的欄位：後端是部分更新，沒帶的欄位維持現值。
   空白（還沒打完）與非數字的草稿不送——清空的欄位在儲存時還原成基準值，
   不可把空字串轉成 0 存進去。 */
export function buildPayload(form, baseline) {
  const payload = {};
  for (const key of UPDATE_KEYS) {
    const value = form?.[key];
    if (value === "" || value === null || value === undefined) continue;
    const number = Number(value);
    if (Number.isNaN(number) || number === Number(baseline?.[key])) continue;
    payload[key] = number;
  }
  return payload;
}

/* 所有超出允許範圍（或整數欄位填了小數）的欄位；都合法回傳空陣列。
   一次列出全部，不只第一欄——一次改好幾個閾值時，使用者要一次看見所有問題。
   只檢查與基準值不同的欄位：資料庫裡已存的舊值（例如 1.25 這類 step 0.1
   對不上的值）不該擋住只改別一欄的存檔 */
function findOutOfRangeFields(form, baseline) {
  const outOfRange = [];
  for (const key of UPDATE_KEYS) {
    const limit = SCHEDULER_FIELD_LIMITS[key];
    const value = form?.[key];
    if (!limit || value === "" || value === null || value === undefined) continue;
    const number = Number(value);
    if (Number.isNaN(number)) continue;
    if (baseline && number === Number(baseline[key])) continue;
    if (number < limit.min || number > limit.max || (limit.integer && !Number.isInteger(number))) {
      outOfRange.push(key);
    }
  }
  return outOfRange;
}

function fieldLabelMap(groups) {
  const labels = new Map();
  for (const group of groups ?? []) {
    const fields = group.rows
      ? group.rows.flatMap((row) => row.fields ?? [])
      : (group.fields ?? []);
    for (const field of fields) {
      if (field?.key && field?.label) labels.set(field.key, field.label);
    }
  }
  return labels;
}

/* 後端 422 的逐欄位錯誤對應成畫面上的欄位名稱，一次顯示全部。
   欄位不在本頁（或沒有 loc）時退回後端訊息原文，不捏造欄位名稱 */
export function formatSchedulerValidationErrors(errors, groups, t) {
  if (!Array.isArray(errors) || errors.length === 0) return null;
  const labels = fieldLabelMap(groups);
  const parts = [];
  for (const error of errors) {
    if (!error || typeof error.msg !== "string" || !error.msg) continue;
    const field = typeof error.field === "string" ? error.field : "";
    const label = field ? (labels.get(field) ?? field) : "";
    parts.push(label ? t("SettingsPage.toastValidationError", { field: label, detail: error.msg }) : error.msg);
  }
  return parts.length ? parts.join("\n") : null;
}

/* ── 資源排程 ──────────────────────────────────────── */
/* 依性質與生效時機分卡：放置權重改了立即影響下一次落點，排程開機下個
   週期生效，練習時段與到期提醒是使用者體驗設定（與放置演算法無關） */
function useSchedulerGroups(t) {
  return useMemo(() => [
    {
      title: t("SettingsPage.placementOvercommitTitle"),
      effect: "immediate",
      /* 頁面導覽的錨點（UserGuide pageGuides/systemSettings.js） */
      guideProps: { "data-guide": "scheduler-placement" },
      fields: [
        { key: "cpu_overcommit_ratio", label: t("SettingsPage.cpuOvercommitRatio"), step: 0.1 },
        { key: "disk_overcommit_ratio", label: t("SettingsPage.diskOvercommitRatio"), step: 0.1 },
        /* RAM 只放寬「已分配」的總量；實際用量仍不能超過實體記憶體 */
        { key: "memory_overcommit_ratio", label: t("SettingsPage.memoryOvercommitRatio"), step: 0.1, hint: t("SettingsPage.memoryOvercommitRatioHint") },
        { key: "placement_reassignment_cost", label: t("SettingsPage.placementReassignmentCost"), step: 0.01 },
      ],
    },
    {
      title: t("SettingsPage.resourceThresholdsTitle"),
      effect: "immediate",
      guideProps: { "data-guide": "scheduler-thresholds" },
      /* 15 個閾值照資源分成 5 組、一組一列：列首放組名，三格只寫短名（餘裕／警戒…）。
         完整名稱（「CPU 峰值餘裕」）留在輸入框的 aria-label，報讀時不會只聽到「餘裕」；
         AI 助手的畫面說明（backend/config/assistant/screens/scheduler.yaml）也是用完整名稱
         對照，語系檔的這些鍵不能刪 */
      rows: [
        {
          key: "cpuPeak",
          title: t("SettingsPage.thresholdGroupCpuPeak"),
          fields: [
            { key: "placement_peak_cpu_margin", short: t("SettingsPage.thresholdColMargin"), label: t("SettingsPage.placementPeakCpuMargin"), step: 0.01 },
            { key: "placement_cpu_peak_warn_share", short: t("SettingsPage.thresholdColWarnShare"), label: t("SettingsPage.placementCpuPeakWarnShare"), step: 0.01 },
            { key: "placement_cpu_peak_high_share", short: t("SettingsPage.thresholdColHighShare"), label: t("SettingsPage.placementCpuPeakHighShare"), step: 0.01 },
          ],
        },
        {
          key: "memoryPeak",
          title: t("SettingsPage.thresholdGroupMemoryPeak"),
          fields: [
            { key: "placement_peak_memory_margin", short: t("SettingsPage.thresholdColMargin"), label: t("SettingsPage.placementPeakMemoryMargin"), step: 0.01 },
            { key: "placement_memory_peak_warn_share", short: t("SettingsPage.thresholdColWarnShare"), label: t("SettingsPage.placementMemoryPeakWarnShare"), step: 0.01 },
            { key: "placement_memory_peak_high_share", short: t("SettingsPage.thresholdColHighShare"), label: t("SettingsPage.placementMemoryPeakHighShare"), step: 0.01 },
          ],
        },
        {
          key: "loadavg",
          title: t("SettingsPage.thresholdGroupLoadavg"),
          /* LoadAvg 一律以實體核計（不乘 CPU 超配倍率）：說明放組名下只出現一次 */
          hint: t("SettingsPage.placementLoadavgPerPhysicalCoreHint"),
          fields: [
            { key: "placement_loadavg_warn_per_core", short: t("SettingsPage.thresholdColWarn"), label: t("SettingsPage.placementLoadavgWarnPerCore"), step: 0.1 },
            { key: "placement_loadavg_max_per_core", short: t("SettingsPage.thresholdColMax"), label: t("SettingsPage.placementLoadavgMaxPerCore"), step: 0.1 },
            { key: "placement_loadavg_penalty_weight", short: t("SettingsPage.thresholdColPenaltyWeight"), label: t("SettingsPage.placementLoadavgPenaltyWeight"), step: 0.01 },
          ],
        },
        {
          key: "disk",
          title: t("SettingsPage.thresholdGroupDisk"),
          fields: [
            { key: "placement_disk_contention_warn_share", short: t("SettingsPage.thresholdColWarnShare"), label: t("SettingsPage.placementDiskContentionWarnShare"), step: 0.01 },
            { key: "placement_disk_contention_high_share", short: t("SettingsPage.thresholdColMaxShare"), label: t("SettingsPage.placementDiskContentionHighShare"), step: 0.01 },
            { key: "placement_disk_penalty_weight", short: t("SettingsPage.thresholdColPenaltyWeight"), label: t("SettingsPage.placementDiskPenaltyWeight"), step: 0.01 },
          ],
        },
        {
          key: "resourceWeight",
          title: t("SettingsPage.thresholdGroupResourceWeight"),
          fields: [
            { key: "placement_resource_weight_cpu", short: t("SettingsPage.thresholdColCpu"), label: t("SettingsPage.placementResourceWeightCpu"), step: 0.01 },
            { key: "placement_resource_weight_memory", short: t("SettingsPage.thresholdColRam"), label: t("SettingsPage.placementResourceWeightMemory"), step: 0.01 },
            { key: "placement_resource_weight_disk", short: t("SettingsPage.thresholdColDisk"), label: t("SettingsPage.placementResourceWeightDisk"), step: 0.01 },
          ],
        },
      ],
    },
    {
      title: t("SettingsPage.scheduledBootTitle"),
      effect: "nextCycle",
      guideProps: { "data-guide": "scheduler-boot" },
      fields: [
        { key: "scheduled_boot_batch_size", label: t("SettingsPage.scheduledBootBatchSize") },
        { key: "scheduled_boot_batch_interval_seconds", label: t("SettingsPage.scheduledBootBatchIntervalSeconds") },
        { key: "scheduled_boot_lead_time_minutes", label: t("SettingsPage.scheduledBootLeadTimeMinutes"), hint: t("SettingsPage.scheduledBootLeadTimeMinutesHint") },
        { key: "window_grace_period_minutes", label: t("SettingsPage.windowGracePeriodMinutes"), hint: t("SettingsPage.windowGracePeriodMinutesHint") },
      ],
    },
    {
      title: t("SettingsPage.practiceExpiryTitle"),
      /* 練習時段每次開快速練習時重讀、到期提醒前端直接讀設定：存檔後立刻套用 */
      effect: "immediate",
      guideProps: { "data-guide": "scheduler-practice" },
      fields: [
        { key: "practice_session_hours", label: t("SettingsPage.practiceSessionHours") },
        { key: "practice_warning_minutes", label: t("SettingsPage.practiceWarningMinutes") },
        { key: "expiry_warning_hours", label: t("SettingsPage.expiryWarningHours"), hint: t("SettingsPage.expiryWarningHoursHint") },
      ],
    },
  ], [t]);
}

const FIELD_COUNT_GRID = { 3: styles.numberGridThree, 4: styles.numberGridFour };

/* 有 short 的欄位畫面只顯示短名，完整名稱給 aria-label（短名一定是完整名稱的一部分，符合 label-in-name） */
function NumberField({ field, value, setField, saving }) {
  const { t } = useTranslation("system");
  const limit = SCHEDULER_FIELD_LIMITS[field.key];
  return (
    <label className={styles.field}>
      <span>{field.short ?? field.label}</span>
      <input
        type="number"
        min={limit?.min}
        max={limit?.max}
        step={field.step ?? 1}
        value={value}
        aria-label={field.short ? field.label : undefined}
        disabled={saving}
        /* 清空時保留空字串：Number("") 會變成 0，畫面立刻補上 0、儲存也會把 0 存進去 */
        onChange={(e) => setField(field.key, e.target.value === "" ? "" : Number(e.target.value))}
      />
      {field.hint && <em className={styles.fieldHint}>{field.hint}</em>}
      {/* 有 hint 的欄位也要顯示範圍，免得使用者不知道上下限；memory 超配比的
          hint 已寫明 1～2 倍，不再重複顯示範圍 */}
      {limit && field.key !== "memory_overcommit_ratio" && (
        <em className={styles.fieldHint}>{t("SettingsPage.fieldRange", { min: limit.min, max: limit.max })}</em>
      )}
    </label>
  );
}

/* 閾值卡的一列＝一組：組名（＋說明）在列首，三個欄位在右 */
function ThresholdRow({ row, form, setField, saving }) {
  const id = useId();
  const titleId = `${id}-title`;
  const hintId = `${id}-hint`;
  return (
    <div
      role="group"
      className={styles.thresholdRow}
      aria-labelledby={titleId}
      aria-describedby={row.hint ? hintId : undefined}
    >
      <div className={styles.thresholdRowHead}>
        <span id={titleId} className={styles.thresholdRowTitle}>{row.title}</span>
        {row.hint && <span id={hintId} className={styles.fieldHint}>{row.hint}</span>}
      </div>
      {row.fields.map((f) => (
        <NumberField key={f.key} field={f} value={form[f.key]} setField={setField} saving={saving} />
      ))}
    </div>
  );
}

function SchedulerForm({ form, setField, onSave, saving, dirty, onRestore }) {
  const { t } = useTranslation("system");
  const SCHEDULER_GROUPS = useSchedulerGroups(t);
  /* 關掉瀏覽器的原生驗證：min 會成為 step 的起算點，資料庫裡已存的
     1.25 這類值會被判 stepMismatch、擋下整張表單；範圍檢查改由
     handleSave 的 findOutOfRangeFields 處理，min／max／step 仍保留供上下鍵使用 */
  return (
    <form className={styles.panelStack} onSubmit={onSave} noValidate>
      {SCHEDULER_GROUPS.map((group) => (
        <div key={group.title} className={`${styles.card} ${styles.numberCard}`} {...group.guideProps}>
          <div className={styles.cardHead}>
            <h2 className={styles.cardTitle}>{group.title}</h2>
            {group.effect && (
              <span className={`${styles.badge} ${group.effect === "immediate" ? styles.badge_success : styles.badge_info}`}>
                {group.effect === "immediate" ? t("SettingsPage.effectImmediate") : t("SettingsPage.effectNextCycle")}
              </span>
            )}
          </div>
          {group.rows ? (
            <div className={styles.thresholdMatrix}>
              {group.rows.map((row) => (
                <ThresholdRow key={row.key} row={row} form={form} setField={setField} saving={saving} />
              ))}
            </div>
          ) : (
            /* 依欄位數挑欄數（4 個：一列四格／2×2；3 個：一列三格），不會剩一格落單 */
            <div className={`${styles.numberGrid} ${FIELD_COUNT_GRID[group.fields.length] ?? ""}`}>
              {group.fields.map((f) => (
                <NumberField key={f.key} field={f} value={form[f.key]} setField={setField} saving={saving} />
              ))}
            </div>
          )}
        </div>
      ))}

      <div className={styles.saveBar} data-guide="scheduler-save">
        {dirty && (
          <button type="button" className={styles.btnSecondary} disabled={saving} onClick={onRestore}>
            {t("SettingsPage.restore")}
          </button>
        )}
        <button type="submit" className={styles.btnPrimary} disabled={!dirty || saving}>
          {saving ? t("SettingsPage.saving") : t("SettingsPage.saveSchedulerSettings")}
        </button>
      </div>
    </form>
  );
}

/* ── Page ──────────────────────────────────────────── */
export default function SchedulerPage() {
  const { t } = useTranslation("system");
  const toast = useToast();
  const schedulerGroups = useSchedulerGroups(t);
  /* 設定走 TanStack Query 讀（不輪詢、不因切回分頁重抓）；表單只在第一次拿到資料時初始化，
     之後的背景重抓不會蓋掉正在編輯的欄位 */
  const configQuery = usePveConfigQuery();
  const configCache = useProxmoxConfigCacheUpdater();
  /* 還沒拿到設定時表單是 null：載入失敗要顯示可重試的錯誤畫面，
     不可先畫出全空白的可編輯表單讓人誤以為設定遺失 */
  const [form, setForm] = useState(null);
  const [baseline, setBaseline] = useState(null);
  const [saving, setSaving] = useState(false);
  const dirty = Boolean(form && baseline && UPDATE_KEYS.some((key) => form[key] !== baseline[key]));
  useUnsavedChangesGuard(dirty);

  /* 進頁時快取若已過期會重抓：那次重抓回來前不初始化表單（維持載入中）。不然表單會先填快取裡的舊設定，
     之後的新資料又被「只初始化一次」略過，存檔時把別的管理員剛改的設定整份蓋回去。
     重抓失敗時仍用手上的資料；5 秒內回到頁面不會重抓，快取就夠新 */
  const configReady = configQuery.data !== undefined && !(configQuery.isFetching && !configQuery.isFetchedAfterMount);
  useEffect(() => {
    if (form !== null || !configReady) return;
    const next = buildFormFromConfig(configQuery.data);
    setForm(next);
    setBaseline(next);
  }, [form, configReady, configQuery.data]);

  /* 從沒載到資料就失敗時顯示錯誤畫面（重抓期間維持、不閃回轉圈，按重試才回到載入中） */
  const { error: loadError, retry: retryLoad } = useLoadError(configQuery);
  const loadFailedMessage = useLoadFailureMessage(configQuery, t("SettingsPage.toastLoadSchedulerFailed"));
  useEffect(() => {
    if (loadFailedMessage) toast.error(loadFailedMessage);
  }, [loadFailedMessage, toast]);

  const setField = useCallback((name, value) => {
    setForm((prev) => (prev ? { ...prev, [name]: value } : prev));
  }, []);

  async function handleSave(e) {
    e.preventDefault();
    if (!form || !baseline) return;
    const submitted = form;
    const payload = buildPayload(submitted, baseline);
    /* 只有清空的欄位（或沒實際變更）時不送：清空的欄位還原成基準值，
       不可把空欄位當成 0 送出去 */
    if (Object.keys(payload).length === 0) {
      setForm(baseline);
      return;
    }
    const outOfRange = findOutOfRangeFields(submitted, baseline);
    if (outOfRange.length > 0) {
      const labels = fieldLabelMap(schedulerGroups);
      toast.error(outOfRange.map((key) => {
        const limit = SCHEDULER_FIELD_LIMITS[key];
        const field = labels.get(key) ?? key;
        /* 整數欄位填小數時，說「必須介於 min 到 max 之間」說不通，要另外指出必須是整數 */
        if (limit.integer && !Number.isInteger(Number(submitted[key]))) {
          return t("SettingsPage.toastFieldOutOfRangeInteger", { field, min: limit.min, max: limit.max });
        }
        return t("SettingsPage.toastFieldOutOfRange", { field, min: limit.min, max: limit.max });
      }).join("\n"));
      return;
    }
    setSaving(true);
    try {
      const updated = await ProxmoxConfigService.updateConfig(payload);
      configCache.setConfig(updated);
      /* 回應缺的欄位保留基準值（後端回整份設定時等於全數更新） */
      const nextBaseline = {};
      for (const key of UPDATE_KEYS) nextBaseline[key] = updated?.[key] !== undefined ? updated[key] : baseline[key];
      /* 儲存期間又改過的欄位保留使用者的編輯、其餘換成回應值，否則期間的修改會被整份覆蓋掉 */
      setForm((prev) => {
        if (!prev) return nextBaseline;
        const merged = { ...nextBaseline };
        for (const key of UPDATE_KEYS) if (prev[key] !== submitted[key]) merged[key] = prev[key];
        return merged;
      });
      setBaseline(nextBaseline);
      toast.success(t("SettingsPage.toastSettingsSaved"));
    } catch (err) {
      /* 後端仍回 422 時（例如前端檢查漏掉的情況），用 loc 對應的欄位名稱
         指出是哪幾欄出錯，一次顯示全部，不只第一筆 */
      const validationMessage = formatSchedulerValidationErrors(err?.validationErrors, schedulerGroups, t);
      toast.error(validationMessage ?? err?.message ?? t("SettingsPage.toastSaveSettingsFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className={styles.page}>
      <PageHeader title={t("SettingsPage.schedulerTitle")} />
      <div className={styles.content}>
        {!form && loadError ? (
          <ErrorState onRetry={() => retryLoad()} />
        ) : !form ? (
          <LoadingState fullPage text={t("SettingsPage.loadingSettings")} />
        ) : (
          <SchedulerForm
            form={form}
            setField={setField}
            onSave={handleSave}
            saving={saving}
            dirty={dirty}
            onRestore={() => setForm(baseline)}
          />
        )}
      </div>
    </div>
  );
}
