import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import styles from "./ResourceDetailPage.module.scss";
import sl from "./SpecificationsTab.module.scss";
import GpuCard from "./GpuCard";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { isNotFound } from "../../../../services/api";
import MIcon from "../../../../components/MIcon";
import { useConfirm } from "../../../../components/ConfirmDialog/ConfirmProvider";
import { useAuth } from "../../../../contexts/AuthContext";
import { ResourcesService } from "../../../../services/resources";
import { growthRange, quotaRemaining, sliderTicks } from "../../../../utils/quotaLimits";
import {
  resourceDetailKeys,
  useLoadError,
  useRefreshResourceDetail,
  useResourceDetailCacheUpdater,
  useResourceQuery,
  useSpecsQuery,
} from "../../../../queries/resourceDetail";
import { useMyQuotaUsageQuery, useQuotaCacheUpdater } from "../../../../queries/quotas";
import {
  SPEC_APPLY_POLL_INTERVAL,
  isApplying,
  useAllSpecChangeRequestsQuery,
  useMySpecChangeRequestsQuery,
  useSpecChangeRequestCacheUpdater,
} from "../../../../queries/specChangeRequests";
import NumberInput from "../../../../components/NumberInput/NumberInput";
import {
  SpecChangeRequestsService,
  canApplySpecRequest,
  canCancelSpecRequest,
  gpuApplyConfirmMessage,
  isDirectSpecRequest,
  isOpenSpecRequest,
  specRequestChangeLabel,
  specRequestDisplayStatus,
} from "../../../../services/specChangeRequests";
import { useToast } from "../../../../hooks/useToast";
import { focusInvalidField } from "../../../../utils/focusField";
import { isAdminUser } from "../../../../utils/roles";
import { codePointLength } from "../../../../utils/passwordChars";

/* 拉桿範圍與後端 SpecChangeRequestCreate 的限制一致 */
const CORE_MIN = 1;
const CORE_MAX = 32;
const MEM_MIN = 512;
const MEM_MAX = 65536;
const MEM_STEP = 512;
const DISK_MAX = 1000;
const CORE_TICKS = [1, 4, 8, 16, 24, 32];
/* 記憶體刻度不放 8GB：與最左邊的 0.5GB 距離太近，標籤會疊在一起 */
const MEM_TICKS = [512, 16384, 32768, 49152, 65536];

function formatGb(mb) {
  const gb = mb / 1024;
  return Number.isInteger(gb) ? String(gb) : gb.toFixed(1);
}

/** 帶正負號的差值；負號用 U+2212，比連字號好認 */
function signed(delta) {
  return `${delta > 0 ? "+" : "−"}${Math.abs(delta)}`;
}

function signedGb(deltaMb) {
  return `${deltaMb > 0 ? "+" : "−"}${formatGb(Math.abs(deltaMb))}`;
}

/** 磁碟拉桿的刻度：兩端固定，中間挑整數刻度、最多 4 個，且不擠在兩端 */
function diskTicks(min, max) {
  const span = max - min;
  if (span <= 0) return [min];
  const step = span >= 400 ? 100 : span >= 150 ? 50 : 10;
  const inner = [];
  for (let v = Math.ceil(min / step) * step; v < max; v += step) {
    if (v - min >= span * 0.12 && max - v >= span * 0.12) inner.push(v);
  }
  const keepEvery = Math.max(1, Math.ceil(inner.length / 4));
  return [min, ...inner.filter((_, i) => i % keepEvery === 0), max];
}

/** 這台機器目前還在流程中的申請（最多一張：後端擋重複送單） */
function findOpenRequest(list, vmid) {
  return (list ?? [])
    .filter((r) => r.vmid === vmid && isOpenSpecRequest(r))
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0] ?? null;
}

/** 最近一張已套用但自動開機失敗的申請：規格已改，但機器還關著要提醒 */
function findAppliedWithWarning(list, vmid) {
  const time = (value) => {
    const parsed = value ? Date.parse(value) : 0;
    return Number.isNaN(parsed) ? 0 : parsed;
  };
  const applied = (list ?? [])
    .filter((r) => r.vmid === vmid && r.status === "approved" && r.apply_status === "applied")
    .sort((a, b) => time(b.applied_at ?? b.created_at) - time(a.applied_at ?? a.created_at)
      || time(b.created_at) - time(a.created_at));
  /* 只看最新已套用的那一筆 outcome；較新的成功套用不能遺留舊警告。 */
  const latest = applied[0];
  return latest?.apply_error ? latest : null;
}

/** 這台最新一張顯卡調整申請的簽章（id|status|apply_status|applied_at）；沒有顯卡申請是空字串 */
function gpuRequestSignature(list, vmid) {
  const latest = list
    .filter((r) => r.vmid === vmid && r.change_type === "gpu")
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0];
  return latest ? [latest.id, latest.status, latest.apply_status, latest.applied_at].join("|") : "";
}

/** 管理員那份清單（listAll 回 { data, count }）只取申請本身，和「我的申請」同一個形狀 */
const selectRequestRows = (res) => res?.data ?? [];

/** 管理員：套用中、interrupted 或狀態不明時 5 秒重試；其他時候不輪詢 */
const adminRequestsPollInterval = (query) => {
  const rows = query.state.data?.data;
  const unknown = query.state.data === undefined || Boolean(query.state.error);
  const interrupted = (rows ?? []).some((request) => request.apply_status === "interrupted");
  return unknown || isApplying(rows) || interrupted ? SPEC_APPLY_POLL_INTERVAL : false;
};

/** 套用確認的內文：顯卡調整可能要搬移、時間差很多，不沿用寫了「約 1～3 分鐘」的那一句（「我的申請」同一套） */
function applyConfirmMessage(request, t) {
  return gpuApplyConfirmMessage(request, t) ?? t("SpecificationsTab.confirmApplyMessage");
}

/** 撤銷確認的內文：一般使用者撤銷自己的申請；管理員撤銷的是申請人送出的、或管理員直接調整的那一張 */
function cancelConfirmMessage(request, isAdmin, t) {
  if (!isAdmin) return t("SpecificationsTab.confirmCancelMessage");
  return isDirectSpecRequest(request)
    ? t("SpecificationsTab.adminConfirmCancelDirectMessage")
    : t("SpecificationsTab.adminConfirmCancelMessage");
}

function OpenRequestNotice({ request, isAdmin, viewerId, busy, requestStateUnknown = false, onApply, onCancel }) {
  const { t } = useTranslation("personal");
  const display = specRequestDisplayStatus(request);
  const statusLabel = display.labelKey ? t(display.labelKey) : display.key;
  const showApply = canApplySpecRequest(request);
  /* 管理員直接調整的申請掛在擁有者名下：擁有者可以重新套用，但只有管理員能撤銷（後端也擋） */
  const showCancel = canCancelSpecRequest(request, { isAdmin });
  /* 管理員看的是別人的申請：「您的申請已核准」不對，改說在等申請人套用、也可以代為套用 */
  const othersRequest = isAdmin && request.user_id !== viewerId;

  let line;
  switch (display.key) {
    case "pending":
      /* 管理員不是等審核的人，而是審核的人：請他到申請審核頁處理 */
      line = isAdmin ? t("SpecificationsTab.adminNoticePending") : t("SpecificationsTab.noticePending");
      break;
    case "ready":
      line = othersRequest ? t("SpecificationsTab.adminNoticeReady") : t("SpecificationsTab.noticeReady");
      break;
    case "applying":
      line = t("SpecificationsTab.noticeApplying");
      break;
    case "apply_failed":
      line = t("SpecificationsTab.noticeApplyFailed", {
        error: request.apply_error ?? t("SpecificationsTab.unknownError"),
      });
      break;
    case "apply_interrupted":
      /* 鎖定期內後端把 can_apply 設成 false：沒有「重新套用」可按，
         說明要寫在等保護期結束，不要叫使用者按不存在的按鈕 */
      line = showApply
        ? t("SpecificationsTab.noticeInterrupted")
        : t("SpecificationsTab.noticeInterruptedWaiting");
      break;
    default:
      line = statusLabel;
  }

  return (
    <div className={`${styles.noteBox} ${styles.noteCard}`}>
      <span className={styles.noteBoxTitle}>
        <MIcon name={display.key === "applying" ? "hourglass_top" : "tune"} size={14} />
        {t("SpecificationsTab.noticeTitle", { status: statusLabel })}
      </span>
      {/* 管理員直接調整的申請：理由是後端固定的英文句子，不顯示，只標明是管理員直接調整 */}
      {isDirectSpecRequest(request) && (
        <span className={styles.noteBoxLine}>{t("SpecRequest.directByAdmin")}</span>
      )}
      <span className={styles.noteBoxLine}>{specRequestChangeLabel(request, t)}</span>
      <span className={styles.noteBoxLine}>{line}</span>
      {(showApply || showCancel) && (
        <div className={styles.noteActions}>
          {showApply && (
            <button type="button" className={styles.btnPrimary} disabled={busy || requestStateUnknown} onClick={onApply}>
              <MIcon name="play_arrow" size={16} />
              {display.key === "ready" ? t("SpecificationsTab.applyNewSpec") : t("SpecificationsTab.reapply")}
            </button>
          )}
          {showCancel && (
            <button type="button" className={styles.btnDangerOutline} disabled={busy || requestStateUnknown} onClick={onCancel}>
              {t("SpecificationsTab.cancelRequest")}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * 規格拉桿：標題列右側是可直接鍵入的數字框，下面是拉桿、刻度與「目前值」標記，
 * 最底下顯示目前值與相對於目前的變化量。
 * value／min／max／step 是拉桿的原始單位；數字框可用另一個單位（記憶體用 GB）。
 * 數字框輸入中只要落在範圍內就即時呼叫 onInput（對齊步進），超出範圍等離開欄位才夾值。
 * 目前值不是數字（例如 LXC 沒設核心上限）時 current 給 null，由 changed 決定要不要顯示變化標籤。
 */
export function SliderField({
  id, label, unit, wide, disabled,
  min, max, step, value, current, ticks, onChange,
  inputValue, inputMin, inputMax, inputStep, inputPlaceholder, onInput, onClearInput,
  currentText, deltaText, limitText, changed: changedProp, onReset,
}) {
  const { t } = useTranslation("personal");
  const pct = (v) => `${((v - min) / (max - min || 1)) * 100}%`;
  const changed = changedProp ?? (current != null && value !== current);
  const showMark = current != null && current > min && current < max;

  return (
    <div className={`${sl.field} ${disabled ? sl.fieldDisabled : ""} ${wide ? sl.gridWide : ""}`}>
      <div className={sl.labelRow}>
        <label htmlFor={id} className={sl.label}>{label}</label>
        <div className={sl.valueBox}>
          <NumberInput
            className={sl.numInput}
            min={inputMin}
            max={inputMax}
            step={inputStep}
            value={inputValue}
            placeholder={inputPlaceholder}
            disabled={disabled}
            aria-label={label}
            onCommit={onInput}
            /* 清空數字框時（例如核心數回到「不限」），NumberInput 不會呼叫 onCommit；
               在這裡攔截，讓呼叫端能把草稿清回目前值 */
            onChange={(e) => {
              if (e.target.value.trim() === "") onClearInput?.();
            }}
          />
          <span className={sl.unit}>{unit}</span>
        </div>
      </div>
      <div className={sl.track}>
        {showMark && (
          <span
            className={sl.currentMark}
            style={{ left: pct(current) }}
            title={t("SpecificationsTab.currentMarker")}
            aria-hidden="true"
          />
        )}
        <input
          id={id}
          type="range"
          className={sl.slider}
          min={min}
          max={max}
          step={step}
          value={value}
          disabled={disabled}
          onChange={(e) => onChange(Number(e.target.value))}
        />
      </div>
      <div className={sl.ticks}>
        {ticks.map((tk) => (
          <span key={tk.value} style={{ left: pct(tk.value) }}>{tk.label}</span>
        ))}
      </div>
      <div className={sl.meta}>
        <span>{currentText}</span>
        {changed && (
          <span className={`${sl.delta} ${current != null && value > current ? sl.deltaUp : sl.deltaDown}`}>{deltaText}</span>
        )}
        {changed && onReset && !disabled && (
          <button type="button" className={styles.btnSecondary} onClick={onReset}>
            {t("SpecificationsTab.resetToCurrent")}
          </button>
        )}
      </div>
      {limitText && <p className={sl.limit}>{limitText}</p>}
    </div>
  );
}

export default function SpecificationsTab({ vmid }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  const detailCache = useResourceDetailCacheUpdater();
  const refreshDetail = useRefreshResourceDetail();
  const requestCache = useSpecChangeRequestCacheUpdater();
  const quotaCache = useQuotaCacheUpdater();
  const queryClient = useQueryClient();

  /* /specs 回的是實際生效值（cpu_cores / memory_mb / disk_gb），不是 Proxmox 原始 config。
     表單用：不輪詢、切回視窗也不重抓，只在套用完成或管理員改完後重抓 */
  const specsQuery = useSpecsQuery(vmid);
  const config = specsQuery.data ?? null;
  /* 從沒載到就失敗才顯示錯誤；之後的重抓期間維持錯誤畫面、不閃轉圈圈（見 useLoadError） */
  const { error } = useLoadError(specsQuery);

  // 課堂與快速練習的機器照課程環境版本建立，規格不接受個別調整；
  // 資源的 can_request_spec_change 為 false 時鎖住整張調整表單（查不到時當成可以調整）。
  const resourceQuery = useResourceQuery(vmid, { refetchInterval: false });
  const specFixed = resourceQuery.data?.can_request_spec_change === false;

  /* 一般使用者看自己的申請進度（有申請套用中時查詢自己會加快到每 5 秒一次）。
     管理員的 CPU／記憶體／磁碟直接套用不走申請，但這台可能有別人送的申請、或管理員直接調整的顯卡，
     所以改看這台機器的全部申請：一樣顯示進行中的那一張並鎖住表單。申請清單讀不到時
     也鎖住表單（避免重複送單），但說明要寫「無法確認申請狀態」，不能寫成已有處理中的申請 */
  const requestsQuery = useMySpecChangeRequestsQuery({ enabled: !isAdmin });
  const adminRequestsQuery = useAllSpecChangeRequestsQuery({ vmid }, {
    enabled: isAdmin,
    refetchInterval: adminRequestsPollInterval,
    select: selectRequestRows,
  });
  const requests = isAdmin ? adminRequestsQuery.data : requestsQuery.data;
  const activeRequestsQuery = isAdmin ? adminRequestsQuery : requestsQuery;
  /* 無法確認是否已有開單時關閉表單，避免使用者送出會被後端拒絕的重複申請。 */
  const requestsUnknown = requests === undefined || activeRequestsQuery.isError;
  const openRequest = findOpenRequest(requests, vmid);
  const appliedWarning = findAppliedWithWarning(requests, vmid);
  /* 寫入後重抓申請：管理員看的是這台的全部申請那份，一般使用者是「我的申請」 */
  const invalidateRequests = () => (isAdmin ? requestCache.invalidateEveryone() : requestCache.invalidate());

  // 表單值只記使用者動過的部分，null＝沿用目前規格。
  // 核心數的「目前」可能是 null（LXC 不設 cores 時可用整台主機的 CPU），使用者動過拉桿才會變成數字
  const [coresDraft, setCores] = useState(null);
  const [memoryDraft, setMemory] = useState(null);
  const [diskDraft, setDisk] = useState(null);
  /* 目前規格重抓到新值（套用完成、管理員直接改完）時，表單回到新的目前值 */
  useEffect(() => {
    setCores(null);
    setMemory(null);
    setDisk(null);
  }, [config]);
  const [reason, setReason] = useState("");
  const [reasonInvalid, setReasonInvalid] = useState(false);
  const reasonRef = useRef(null);
  const [busy, setBusy] = useState(false);
  /* 已套用警告的關閉只記這一張申請的 id：下一張套用出新警告時照常顯示 */
  const [dismissedAppliedWarningId, setDismissedAppliedWarningId] = useState(null);
  /* 管理員直接改執行中 VM 的 CPU／記憶體成功後，/specs 仍回舊的生效值；
     用這個狀態提示「已寫入、待重開機」，直到使用者開始編輯或機器關機（重開機中） */
  const [pendingRebootNotice, setPendingRebootNotice] = useState(false);
  useEffect(() => {
    if (coresDraft != null || memoryDraft != null || diskDraft != null) {
      setPendingRebootNotice(false);
    }
  }, [coresDraft, memoryDraft, diskDraft]);
  useEffect(() => {
    if (pendingRebootNotice && resourceQuery.data?.status === "stopped") {
      setPendingRebootNotice(false);
    }
  }, [pendingRebootNotice, resourceQuery.data?.status]);

  /* 套用（關機 → 改規格 → 開機）約 1～3 分鐘；從「套用中」離開（完成、失敗或中斷）時重抓規格，
     讓「目前」數字更新，詳情與機器清單上的規格也跟著換 */
  const applying = openRequest?.apply_status === "applying";
  const wasApplyingRef = useRef(applying);
  useEffect(() => {
    if (wasApplyingRef.current && !applying) {
      detailCache.invalidateSpecs(vmid);
      refreshDetail(vmid);
    }
    wasApplyingRef.current = applying;
  }, [applying, vmid, detailCache, refreshDetail]);

  /* 顯卡清單不輪詢：這台最新一張顯卡調整的簽章一變（新的一張、核准、開始套用、套用完成或失敗）
     就重抓顯卡清單、可選的顯卡與詳情（可能換了卡，也可能把機器搬到別的節點）。
     管理員直接調整可能在兩次輪詢之間就套用完，看不到「套用中」，所以不靠狀態轉換判斷。
     第一次載入不算變動 */
  const gpuSignature = requests === undefined ? null : gpuRequestSignature(requests, vmid);
  const gpuSignatureRef = useRef(null);
  useEffect(() => {
    if (gpuSignature === null) return;
    const previous = gpuSignatureRef.current;
    gpuSignatureRef.current = gpuSignature;
    if (previous === null || previous === gpuSignature) return;
    queryClient.invalidateQueries({ queryKey: resourceDetailKeys.gpus(vmid) });
    queryClient.invalidateQueries({ queryKey: resourceDetailKeys.gpuOptions(vmid) });
    refreshDetail(vmid);
  }, [gpuSignature, vmid, queryClient, refreshDetail]);

  const handleApply = async () => {
    if (!openRequest || requestsUnknown) return;
    const ok = await confirm({
      title: t("SpecificationsTab.confirmApplyTitle"),
      message: applyConfirmMessage(openRequest, t),
      confirmText: t("SpecificationsTab.confirmApplyLabel"),
    });
    if (!ok) return;
    setBusy(true);
    try {
      const res = await SpecChangeRequestsService.apply(openRequest.id);
      /* 就地把這張改成「套用中」：通知列馬上換狀態，清單查詢也隨之改成 5 秒追進度。
         管理員那份清單重抓（invalidate 會取消在途的舊請求，晚到的舊清單不會把「套用中」蓋回去） */
      if (isAdmin) await requestCache.invalidateEveryone();
      else if (res?.request) await requestCache.update(res.request);
      else await requestCache.invalidate();
      toast.success(t("SpecificationsTab.applyStarted"));
    } catch (e) {
      toast.error(e?.message ?? t("SpecificationsTab.applyFailed"));
      await Promise.all([invalidateRequests(), detailCache.invalidateGpus(vmid)]);
    } finally {
      setBusy(false);
    }
  };

  const handleCancel = async () => {
    if (!openRequest || requestsUnknown) return;
    const ok = await confirm({
      title: t("SpecificationsTab.confirmCancelTitle"),
      message: cancelConfirmMessage(openRequest, isAdmin, t),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      /* 回來的是撤銷後的申請（已結案）：就地換掉，通知列隨即消失（管理員那份重抓） */
      const cancelled = await SpecChangeRequestsService.cancel(openRequest.id);
      if (isAdmin) await requestCache.invalidateEveryone();
      else if (cancelled?.id != null) await requestCache.update(cancelled);
      else await requestCache.invalidate();
      toast.success(t("SpecificationsTab.cancelSuccess"));
    } catch (e) {
      toast.error(e?.message ?? t("SpecificationsTab.cancelFailed"));
      await invalidateRequests();
    } finally {
      setBusy(false);
    }
  };

  /* 配額：後端送單、核准、套用都會對「調大的部分」檢查剩餘配額，
     所以拉桿上限＝目前規格＋剩餘配額。管理員直接改規格不走申請、不扣自己的配額。
     不輪詢；送出／撤銷／套用完成後剩餘量會變，申請狀態或目前規格一變就重抓
     （首次載入由查詢自己抓，兩邊都載好之後的變化才重抓） */
  const quotaQuery = useMyQuotaUsageQuery({ enabled: !isAdmin, refetchInterval: false });
  const quotaUsage = isAdmin ? null : quotaQuery.data ?? null;
  const requestsSettled = isAdmin || requestsQuery.data !== undefined || requestsQuery.isError;
  const quotaSignature = config && requestsSettled
    ? [openRequest?.id, openRequest?.apply_status, config.cpu_cores, config.memory_mb, config.disk_gb].join("|")
    : null;
  const quotaSignatureRef = useRef(null);
  useEffect(() => {
    if (quotaSignature === null) return;
    const previous = quotaSignatureRef.current;
    quotaSignatureRef.current = quotaSignature;
    if (!isAdmin && previous !== null && previous !== quotaSignature) quotaCache.invalidateMyUsage();
  }, [quotaSignature, isAdmin, quotaCache]);
  const quotaLeft = quotaRemaining(quotaUsage);
  const currentDisk = config?.disk_gb ?? 0;
  /* 不限 → 設上限時後端把目前值當 0 計算配額（spec_change_delta），拉桿上限跟著一致 */
  const coresRange = growthRange({
    min: CORE_MIN, max: CORE_MAX,
    current: config?.cpu_cores || 0, remaining: quotaLeft.cores,
  });
  const memoryRange = growthRange({
    min: MEM_MIN, max: MEM_MAX, step: MEM_STEP,
    current: config?.memory_mb || MEM_MIN, remaining: quotaLeft.memoryMb,
  });
  /* 磁碟只能放大，拉桿下限就是目前大小；讀不到目前大小時整條停用 */
  const diskMin = currentDisk || 1;
  const diskRange = growthRange({
    min: diskMin, max: Math.max(DISK_MAX, diskMin),
    current: diskMin, remaining: quotaLeft.diskGb,
  });
  /* 後端送單與直接調整都拒絕超過 CORE_MAX／MEM_MAX 的值；目前規格本身可能超過
     （例如在 PVE 上配了 128 GB），所以拉桿上限先夾到後端上限，沒動過時才顯示目前值。
     草稿和目前值不同時也夾到上限，維持目前值（草稿等於目前值）不受影響。 */
  const coresCap = Math.min(coresRange.max, CORE_MAX);
  const memoryCap = Math.min(memoryRange.max, MEM_MAX);
  const coresSliderRange = { ...coresRange, max: coresCap };
  const memorySliderRange = { ...memoryRange, max: memoryCap };
  const coresAboveCap = (config?.cpu_cores ?? 0) > CORE_MAX;
  const memoryAboveCap = (config?.memory_mb ?? 0) > MEM_MAX;
  /* 表單值：沒動過＝目前規格；動過的值在配額晚一步載入時壓回上限（目前規格本身一定在範圍內） */
  const cores = coresDraft == null
    ? (config?.cpu_cores || null)
    : coresDraft === config?.cpu_cores
      ? coresDraft
      : Math.min(coresDraft, coresCap);
  const memory = memoryDraft == null
    ? (config?.memory_mb || 512)
    : memoryDraft === config?.memory_mb
      ? memoryDraft
      : Math.min(memoryDraft, memoryCap);
  const disk = Math.min(diskDraft ?? (config?.disk_gb || 0), diskRange.max);
  const diskChanged = currentDisk > 0 && disk !== currentDisk;
  /* 沒設核心上限時顯示「不限」；只有使用者真的動過 CPU 拉桿／數字框才送核心數 */
  const coresUnlimited = !config?.cpu_cores;
  const coresChanged = config != null && cores != null && cores !== config.cpu_cores;
  const limitText = (range, capKey, value, exhaustedKey = "SpecificationsTab.quotaExhausted") => {
    if (isAdmin || specFixed || !range.quotaCapped) return null;
    return range.exhausted ? t(exhaustedKey) : t(capKey, { max: value });
  };

  const handleSubmit = async () => {
    if (requestsUnknown) return;
    const hasChanges = coresChanged || memory !== config.memory_mb || diskChanged;

    /* 磁碟只能放大：Proxmox resize 只接受增量，縮小會弄壞檔案系統 */
    if (diskChanged && disk < currentDisk) {
      toast.error(t("SpecificationsTab.diskShrinkNotAllowed", { current: currentDisk }));
      return;
    }

    if (isAdmin) {
      if (!hasChanges) {
        toast.error(t("SpecificationsTab.noChanges"));
        return;
      }
      setBusy(true);
      try {
        await ResourcesService.updateSpecDirect(vmid, {
          cores: coresChanged ? cores : undefined,
          memory: memory !== config.memory_mb ? memory : undefined,
          requested_disk: diskChanged ? disk : undefined,
        });
        toast.success(t("SpecificationsTab.updateSuccess"));
        /* 直接清掉草稿：執行中 VM 的 CPU／記憶體要重開機才生效，/specs 重抓仍回舊值，
           只靠「config 換成新物件才清草稿」會讓拉桿留在新值、看起來像沒套用成功 */
        setCores(null);
        setMemory(null);
        setDisk(null);
        if (
          config.resource_type === "qemu"
          && resourceQuery.data?.status === "running"
          && (coresChanged || memory !== config.memory_mb)
        ) {
          setPendingRebootNotice(true);
        }
        /* 規格與詳情一起重抓（總覽的核心數、記憶體與機器清單跟著換） */
        await Promise.all([detailCache.invalidateSpecs(vmid), refreshDetail(vmid)]);
      } catch (e) {
        toast.error(e?.message ?? t("SpecificationsTab.updateFailed"));
        await Promise.all([
          invalidateRequests(),
          detailCache.invalidateSpecs(vmid),
          refreshDetail(vmid),
        ]);
      } finally {
        setBusy(false);
      }
      return;
    }

    if (codePointLength(reason.trim()) < 10) {
      setReasonInvalid(true);
      focusInvalidField(reasonRef.current);
      return;
    }
    if (!hasChanges) {
      toast.error(t("SpecificationsTab.noChanges"));
      return;
    }

    setBusy(true);
    try {
      await SpecChangeRequestsService.create({
        vmid,
        change_type: "combined",
        reason,
        requested_cpu: coresChanged ? cores : undefined,
        requested_memory: memory !== config.memory_mb ? memory : undefined,
        requested_disk: diskChanged ? disk : undefined,
      });
      toast.success(t("SpecificationsTab.requestSubmitted"));
      setReason("");
      /* 新申請要出現在通知列並鎖住表單；同時讓 GPU/options 不保留舊快取。 */
      await Promise.all([requestCache.invalidate(), detailCache.invalidateGpus(vmid)]);
    } catch (e) {
      toast.error(e?.message ?? t("SpecificationsTab.submitFailed"));
      await Promise.all([requestCache.invalidate(), detailCache.invalidateGpus(vmid)]);
    } finally {
      setBusy(false);
    }
  };

  if (error) return isNotFound(error) ? <NotFoundState /> : <ErrorState />;
  if (!config) return <LoadingState />;

  /* 一張處理中就不能再送、也不能再直接改（後端都擋），管理員也一樣等它處理完或撤銷 */
  const formLocked = Boolean(openRequest) || requestsUnknown;
  const inputsDisabled = specFixed || formLocked;

  /* 只有真的有處理中的申請才說「已有一張」；清單讀取失敗時表單照樣鎖住，
     但說明要說無法確認，並提供重試；還沒載好時維持一般說明 */
  const requestsStateUnknown = activeRequestsQuery.isError && !openRequest;
  let desc;
  if (specFixed) desc = t("SpecificationsTab.descFixed");
  else if (requestsStateUnknown) desc = t("SpecificationsTab.descRequestsUnknown");
  else if (openRequest && isAdmin) desc = t("SpecificationsTab.adminLockedDesc");
  else if (isAdmin) desc = t("SpecificationsTab.descAdmin");
  else if (openRequest) desc = t("SpecificationsTab.descLocked");
  else desc = t("SpecificationsTab.descUser");
  /* 已套用的警告都是「自動開機失敗」類：機器已經在跑就不用再提醒手動開機 */
  const showAppliedWarning = Boolean(appliedWarning)
    && !openRequest
    && resourceQuery.data?.status !== "running"
    && dismissedAppliedWarningId !== appliedWarning?.id;

  return (
    <div className={styles.tabStack}>
      {showAppliedWarning && (
        <div className={`${styles.noteBox} ${styles.noteCard}`}>
          <span className={styles.noteBoxTitle}>
            <MIcon name="warning" size={14} />
            {t("SpecificationsTab.appliedWarningTitle")}
          </span>
          <span className={styles.noteBoxLine}>{appliedWarning.apply_error}</span>
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={() => setDismissedAppliedWarningId(appliedWarning.id)}
          >
            {t("SpecificationsTab.appliedWarningDismiss")}
          </button>
        </div>
      )}

      {pendingRebootNotice && (
        <div className={`${styles.noteBox} ${styles.noteCard}`}>
          <span className={styles.noteBoxTitle}>
            <MIcon name="warning" size={14} />
            {t("SpecificationsTab.pendingRebootNotice")}
          </span>
        </div>
      )}

      {openRequest && (
        <OpenRequestNotice
          request={openRequest}
          isAdmin={isAdmin}
          viewerId={user?.id}
          busy={busy}
          requestStateUnknown={requestsUnknown}
          onApply={handleApply}
          onCancel={handleCancel}
        />
      )}

      <div className={styles.card}>
        {/* 標題由外層分頁承擔，卡內只留說明 */}
        <div className={styles.cardHeader}>
          <p className={styles.cardDesc}>{desc}</p>
          {activeRequestsQuery.isError && !specFixed && (
            <button
              type="button"
              className={styles.btnSecondary}
              onClick={() => { void activeRequestsQuery.refetch(); }}
            >
              {t("SpecificationsTab.retryRequests")}
            </button>
          )}
        </div>
        <div className={styles.cardBody}>
          <div className={sl.grid}>
            <SliderField
              id="spec-cores"
              label={t("SpecificationsTab.cpuCoresLabel")}
              unit={t("SpecificationsTab.coresUnit")}
              disabled={inputsDisabled}
              min={CORE_MIN}
              max={coresCap}
              step={1}
              /* 不限時拉桿停在最右端；一拉動就變成設定核心上限 */
              value={cores ?? coresCap}
              current={coresUnlimited ? null : config.cpu_cores}
              changed={coresChanged}
              ticks={sliderTicks(CORE_TICKS, coresSliderRange).map(({ value, label }) => ({ value, label }))}
              onChange={setCores}
              inputValue={cores ?? ""}
              inputMin={CORE_MIN}
              inputMax={coresCap}
              inputStep={1}
              inputPlaceholder={coresUnlimited ? t("SpecificationsTab.coresUnlimited") : undefined}
              onInput={setCores}
              /* 清空數字框＝回到「不限」，不是回到上一個草稿值 */
              onClearInput={() => setCores(null)}
              onReset={() => setCores(null)}
              currentText={coresUnlimited
                ? t("SpecificationsTab.currentCoresUnlimited")
                : t("SpecificationsTab.currentLabel", { value: config.cpu_cores })}
              deltaText={coresUnlimited
                ? t("SpecificationsTab.newCoresCap", { value: cores })
                : t("SpecificationsTab.deltaCores", { delta: signed(cores - config.cpu_cores) })}
              limitText={coresAboveCap
                ? t("SpecificationsTab.backendCapCores")
                : limitText(coresRange, "SpecificationsTab.quotaCapCores", coresRange.max)}
            />
            <SliderField
              id="spec-memory"
              label={t("SpecificationsTab.memoryLabel")}
              unit="GB"
              disabled={inputsDisabled}
              min={MEM_MIN}
              max={memoryCap}
              step={MEM_STEP}
              value={memory}
              current={config.memory_mb}
              ticks={sliderTicks(MEM_TICKS, memorySliderRange, (v) => `${formatGb(v)}GB`).map(({ value, label }) => ({ value, label }))}
              onChange={setMemory}
              inputValue={memory / 1024}
              inputMin={MEM_MIN / 1024}
              inputMax={memoryCap / 1024}
              inputStep={0.5}
              /* 數字框以 GB 輸入（0.5 GB 一格），定稿後換回 MB */
              onInput={(gb) => setMemory(Math.round(gb * 1024))}
              onReset={() => setMemory(null)}
              currentText={t("SpecificationsTab.currentMemoryLabel", { value: formatGb(config.memory_mb) })}
              deltaText={t("SpecificationsTab.deltaGb", { delta: signedGb(memory - config.memory_mb) })}
              limitText={memoryAboveCap
                ? t("SpecificationsTab.backendCapMemory")
                : limitText(memoryRange, "SpecificationsTab.quotaCapGb", formatGb(memoryRange.max))}
            />
            <SliderField
              id="spec-disk"
              wide
              label={t("SpecificationsTab.diskLabel")}
              unit="GB"
              disabled={inputsDisabled || !currentDisk || diskRange.max <= diskRange.min}
              min={diskMin}
              max={diskRange.max}
              step={1}
              value={currentDisk ? disk : diskMin}
              current={currentDisk || null}
              ticks={diskTicks(diskMin, diskRange.max).map((v) => ({ value: v, label: String(v) }))}
              onChange={setDisk}
              inputValue={currentDisk ? disk : diskMin}
              inputMin={diskMin}
              inputMax={diskRange.max}
              inputStep={1}
              onInput={setDisk}
              onReset={() => setDisk(null)}
              currentText={currentDisk
                ? t("SpecificationsTab.currentDiskLabel", { value: currentDisk })
                : t("SpecificationsTab.diskUnknown")}
              deltaText={t("SpecificationsTab.deltaGb", { delta: signed(disk - currentDisk) })}
              limitText={limitText(diskRange, "SpecificationsTab.quotaCapGb", diskRange.max, "SpecificationsTab.quotaExhaustedDisk")}
            />
          </div>

          {!isAdmin && !specFixed && (
            <div className={`${styles.field} ${formLocked ? sl.fieldDisabled : ""} ${reasonInvalid ? styles.fieldInvalid : ""}`}>
              <label htmlFor="spec-reason">{t("SpecificationsTab.reasonLabel")}</label>
              <textarea
                id="spec-reason"
                ref={reasonRef}
                rows={4}
                placeholder={t("SpecificationsTab.reasonHint")}
                aria-invalid={reasonInvalid}
                value={reason}
                disabled={formLocked}
                onChange={(e) => { setReason(e.target.value); setReasonInvalid(false); }}
              />
            </div>
          )}

          {!specFixed && (
            <button
              type="button"
              className={`${styles.btnPrimary} ${sl.applyBtn}`}
              disabled={busy || formLocked}
              onClick={handleSubmit}
            >
              {busy ? t("SpecificationsTab.processing") : isAdmin ? t("SpecificationsTab.applyChanges") : t("SpecificationsTab.submitRequest")}
            </button>
          )}
        </div>
      </div>

      {/* 顯卡只有 VM 有（容器不能掛顯卡）；調整後重抓詳情：機器可能關機、搬到別的節點 */}
      {config.resource_type === "qemu" && (
        <GpuCard
          vmid={vmid}
          isAdmin={isAdmin}
          openRequest={openRequest}
          requestStateUnknown={requestsUnknown}
          onChanged={() => refreshDetail(vmid)}
        />
      )}

      {!isAdmin && !specFixed && (
        <div className={styles.card}>
          <div className={styles.cardHeader}>
            <h2 className={styles.cardTitle}>{t("SpecificationsTab.reviewProcessTitle")}</h2>
          </div>
          <div className={styles.cardBody}>
            <ol className={styles.stepList}>
              <li>{t("SpecificationsTab.step1")}</li>
              <li>{t("SpecificationsTab.step2")}</li>
              <li>{t("SpecificationsTab.step3")}</li>
              <li>{t("SpecificationsTab.step4")}</li>
            </ol>
          </div>
        </div>
      )}
    </div>
  );
}
