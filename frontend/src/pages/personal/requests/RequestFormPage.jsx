import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./RequestFormPage.module.scss";
import i18n from "../../../i18n";
import { LayoutContext } from "../../../layout/layoutContext";
import { useAuth } from "../../../contexts/AuthContext";
import { useUnsavedChangesOptional } from "../../../contexts/UnsavedChangesContext";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { VmRequestsService } from "../../../services/vmRequests";
import { VmRequestAvailabilityService } from "../../../services/vmRequestAvailability";
import { GpuService } from "../../../services/gpu";
import { PoliciesService } from "../../../services/policies";
import { useGpuCacheUpdater, useGpuOptionsQuery } from "../../../queries/gpu";
import { useTemplateCatalogQuery, useTemplatesQuery } from "../../../queries/templates";
import { useLxcOsImagesQuery, useVmOsTemplatesQuery } from "../../../queries/resources";
import { useMyQuotaUsageQuery } from "../../../queries/quotas";
import { useUsernameRulesQuery } from "../../../queries/policies";
import { quotaRemaining, sliderRange, sliderTicks, snapToRange } from "../../../utils/quotaLimits";
import NumberInput from "../../../components/NumberInput/NumberInput";
import AvailabilityPanel from "../../../components/AvailabilityPanel/AvailabilityPanel";
import MIcon from "../../../components/MIcon";
import PageHeader from "../../../components/PageHeader/PageHeader";
import PasswordInput from "../../../components/PasswordInput/PasswordInput";
import PasswordRules from "../../../components/PasswordRules/PasswordRules";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import { WINDOWS_PASSWORD_RULES, windowsPasswordIssues } from "../../../utils/windowsPassword";
import { focusInvalidField } from "../../../utils/focusField";
import { formatShortDateTime } from "../../../utils/formatDate";
import { canTeachUser } from "../../../utils/roles";
import { isGpuUnavailable, isMdevGpu } from "../../../utils/gpuStatus";

/* Hostname normalization — preserves alphanumeric, replaces others with hyphen */
function normalizeHostname(value) {
  return String(value || "")
    .toLowerCase()
    .replace(/[^a-z0-9-]/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 63);
}

/* 記憶體刻度：MB → 「8GB」「4.5GB」 */
function formatMemoryTick(mb) {
  return `${Number((mb / 1024).toFixed(1))}GB`;
}

/* ── Form field primitives ── */
function FieldGroup({ label, hint, required, error, invalid, children, labelRight, name }) {
  return (
    <div className={`${styles.formGroup} ${error || invalid ? styles.formGroupInvalid : ""}`} data-field={name}>
      <label className={styles.label}>
        <span>
          {label}
          {required && <span className={styles.required}> *</span>}
        </span>
        {labelRight && <span className={styles.labelValue}>{labelRight}</span>}
      </label>
      {/* 提示放在控制項前面：擺在欄位下方會被使用者直接忽略 */}
      {hint  && <p className={styles.fieldHint}>{hint}</p>}
      {children}
      {error && <p className={styles.fieldError}>{error}</p>}
    </div>
  );
}

function SelectField({ value, onChange, disabled, children, placeholder, loading = false }) {
  const select = (
    <select
      className={`${styles.select} ${loading ? styles.selectLoading : ""}`}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
    >
      {placeholder && <option value="" disabled>{placeholder}</option>}
      {children}
    </select>
  );
  if (!loading) return select;
  /* 原生 option 放不了圖示，轉圈圖示疊在 select 左側 */
  return (
    <div className={styles.selectWrap}>
      {select}
      <MIcon name="autorenew" size={16} spin className={styles.selectSpinner} />
    </div>
  );
}

/* ── Helpers ── */
const OS_DISPLAY_NAMES = {
  ubuntu: "Ubuntu",
  debian: "Debian",
  alpine: "Alpine",
  centos: "CentOS",
  rockylinux: "Rocky Linux",
  almalinux: "AlmaLinux",
  fedora: "Fedora",
  archlinux: "Arch Linux",
  opensuse: "openSUSE",
  gentoo: "Gentoo",
  devuan: "Devuan",
  nixos: "NixOS",
};
/* 範本名稱結尾加上 -GPU 代表此作業系統需要 GPU */
const GPU_MARKER_RE = /-gpu$/i;
const osNameNeedsGpu = (name) => GPU_MARKER_RE.test(String(name ?? "").trim());
const stripGpuMarker = (name) => String(name ?? "").trim().replace(GPU_MARKER_RE, "");
const withGpuTag = (label, needsGpu) => (needsGpu ? `${label}${i18n.t("RequestFormPage.gpuTagSuffix", { ns: "personal" })}` : label);
const parseLxcImage = (v) => {
  const file = v.split("/").pop() ?? v;
  const base = file.replace(/\.tar\.(zst|gz|xz|bz2)$/, "");
  // 檔名慣例：<distro>-<version>-<variant>_<build>_<arch>，如 ubuntu-22.04-standard_22.04-1_amd64
  // -GPU 可加在副檔名前或版本段前：..._amd64-GPU.tar.zst / ubuntu-22.04-standard-GPU_...
  const pkgRaw = base.split("_")[0];
  const needsGpu = osNameNeedsGpu(base) || osNameNeedsGpu(pkgRaw);
  const pkg = stripGpuMarker(pkgRaw).replace(/-(standard|default|base|minimal)$/, "");
  const [distro, ...rest] = pkg.split("-");
  const displayName = OS_DISPLAY_NAMES[distro.toLowerCase()];
  const label = displayName
    ? (rest.length ? `${displayName} ${rest.join(" ")}` : displayName)
    : stripGpuMarker(base);
  return { label, needsGpu };
};
const formatOstemplate = (v) => parseLxcImage(v).label;
const toDateTimeLocalValue = (value) => {
  if (!value) return "";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (part) => String(part).padStart(2, "0");
  /* 年份要補滿 4 位：不足 4 位的字串不是合法的 datetime-local 值，
     瀏覽器會把欄位清成空白（例如使用者在年份欄打第一個數字時） */
  return `${String(date.getFullYear()).padStart(4, "0")}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
};
const fromDateTimeLocalValue = (value) => value ? new Date(value).toISOString() : "";
const toDateInputValue = (value) => toDateTimeLocalValue(value).slice(0, 10);
const fromDateInputValue = (value, endOfDay = false) => {
  if (!value) return "";
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(
    year,
    month - 1,
    day,
    endOfDay ? 23 : 0,
    endOfDay ? 59 : 0,
    endOfDay ? 59 : 0,
    0,
  );
  return date.toISOString();
};
/* 壓平到當天 00:00 的開始時間若已過去（起始日就是今天），改用現在：
   否則低於欄位 min，瀏覽器會直接擋下送出 */
const startAtNotBeforeNow = (iso) => {
  const date = new Date(iso);
  return !Number.isNaN(date.getTime()) && date > new Date() ? iso : new Date().toISOString();
};

const GPU_OPTIONS_DEBOUNCE_MS = 300;
const ADVISE_DEBOUNCE_MS = 500;
/* 帳號命名政策即時檢查（後端 /policies/username/check）的輸入停頓時間 */
const USERNAME_CHECK_DEBOUNCE_MS = 300;

const EMPTY = [];
const asArray = (value) => (Array.isArray(value) ? value : EMPTY);

/* 學生的應用範本目錄裡的 LXC 範本，轉成與完整母範本清單相同的欄位 */
function catalogLxcTemplates(rows) {
  return rows
    .filter((item) => item.resource_type === "lxc")
    .map((item) => ({
      id: item.id,
      pve_vmid: item.pve_vmid,
      name: item.name,
      description: item.description,
      resource_type: "lxc",
      status: "ready",
      version: item.version,
      default_cores: item.cores,
      default_memory: item.memory_mb,
      default_disk: item.disk_gb,
    }));
}
const formatVramMb = (mb) => (mb >= 1024 ? `${Number.isInteger(mb / 1024) ? mb / 1024 : (mb / 1024).toFixed(1)} GB` : `${mb} MB`);
const gpuUsable = (gpu, profile = "") => {
  if (!gpu || gpu.available_count <= 0 || isGpuUnavailable(gpu)) return false;
  if (!isMdevGpu(gpu)) return true;
  const profiles = gpu.profiles ?? [];
  if (profile) return profiles.some((p) => p.mdev_type === profile && p.creatable);
  return profiles.some((p) => p.creatable && p.vram_mb > 0);
};
/* 送得出去的選擇：卡可用，而且 vGPU 卡一定帶規格、直通卡一定不帶。
   vGPU 卡沒帶規格時，後端會以最大的規格預留顯存 */
const gpuChoiceValid = (gpu, profile) =>
  gpuUsable(gpu, profile) && Boolean(profile) === isMdevGpu(gpu);
/* gpu_profile_picked：規格是不是使用者自己在下拉選的（false＝表單帶入的預設） */
const NO_GPU = { gpu_mapping_id: "", gpu_mdev_profile: "", gpu_profile_picked: false };
/* 規格下拉與申請摘要共用同一個寫法 */
const gpuProfileLabel = (p) => `${p.name || p.mdev_type} — ${formatVramMb(p.vram_mb)}`;
const gpuLabel = (gpu) => {
  const t = (key, opts) => i18n.t(key, { ns: "personal", ...opts });
  /* SR-IOV vGPU 以 framebuffer 可切數為上限（capacity_count），非 VF 插槽數 */
  const capacity = gpu.capacity_count || gpu.device_count;
  const parts = [];
  if (gpu.per_instance_vram_mb > 0) parts.push(t("RequestFormPage.gpuVramPerUnit", { vram: formatVramMb(gpu.per_instance_vram_mb) }));
  if (gpu.total_vram_mb > 0) parts.push(t("RequestFormPage.gpuVramTotal", { vram: formatVramMb(gpu.total_vram_mb) }));
  else if (gpu.vram) parts.push(gpu.vram);
  const vram = parts.length ? ` (${parts.join(", ")})` : "";
  return `${gpu.description || gpu.mapping_id}${vram} ${t("RequestFormPage.gpuAvailability", { available: gpu.available_count, capacity })}${gpu.available_count <= 0 ? t("RequestFormPage.gpuFullSuffix") : ""}`;
};


const AI_DURATION_DAYS = [3, 14, 30, 90];

/* 與月曆同一套判斷：排除已過去的 slot（以 start_at 為準，後端
   對今天已過的小時也回 unavailable），剩下的時段都要放得下
   才算可用；沒有剩餘時段的日子不算。feasible 沒給時退回看 status。 */
function aiSlotIsPast(slot, dateStr) {
  if (slot?.start_at) {
    const start = new Date(slot.start_at);
    if (!Number.isNaN(start.getTime())) return start < new Date();
  }
  if (slot?.end_at) {
    const end = new Date(slot.end_at);
    if (!Number.isNaN(end.getTime())) return end <= new Date();
  }
  if (dateStr && typeof slot?.hour === "number") {
    const [year, month, day] = String(dateStr).split("-").map(Number);
    if (year && month && day) {
      const now = new Date();
      const todayStr = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
      if (dateStr === todayStr) return slot.hour <= now.getHours();
      return new Date(year, month - 1, day, slot.hour) < now;
    }
  }
  return false;
}

function aiSlotBlocksDay(slot) {
  if (typeof slot?.feasible === "boolean") return !slot.feasible;
  return slot?.status !== "available" && slot?.status !== "limited";
}

function aiDayIsAvailable(day) {
  const remaining = (day.slots || []).filter((slot) => !aiSlotIsPast(slot, day.date));
  return remaining.length > 0 && !remaining.some(aiSlotBlocksDay);
}

function buildAiScheduleOptions(availability) {
  const days = (availability?.days || [])
    .filter((day) => aiDayIsAvailable(day))
    .sort((a, b) => String(a.date).localeCompare(String(b.date)));
  const runs = [];
  for (const day of days) {
    const previousRun = runs[runs.length - 1];
    const previousDay = previousRun?.[previousRun.length - 1];
    const expectedDate = previousDay
      ? new Date(`${previousDay.date}T00:00:00`)
      : null;
    expectedDate?.setDate(expectedDate.getDate() + 1);
    if (previousDay && toDateInputValue(expectedDate) === day.date) {
      previousRun.push(day);
    } else {
      runs.push([day]);
    }
  }

  const options = [];
  for (const run of runs) {
    /* 與 AI 配置模式的使用時間選項（3天／2周／1個月／3個月）一致；
       連續可用天數不夠長時多給一個「整段可用」的時段，讓較長的需求有東西可挑 */
    const dayCounts = new Set([...AI_DURATION_DAYS, Math.min(run.length, 90)]);
    for (const dayCount of dayCounts) {
      if (run.length < dayCount) continue;
      const selected = run.slice(0, dayCount);
      const selectedSlots = selected.flatMap((day) => day.slots || []);
      options.push({
        start_at: startAtNotBeforeNow(fromDateInputValue(selected[0].date)),
        end_at: fromDateInputValue(selected[selected.length - 1].date, true),
        status: selectedSlots.some((slot) => slot.status === "limited") ? "limited" : "available",
        summary: i18n.t("RequestFormPage.availableDaysSummary", { ns: "personal", count: dayCount }),
        recommended_nodes: selectedSlots.find((slot) => slot.recommended_nodes?.length)?.recommended_nodes || [],
      });
    }
  }
  return options.slice(0, 12);
}

function scheduleDays(option) {
  /* 算日曆天數，不是經過的時間：起始日是今天時 start_at 已是「現在」
     （例如 14:00），到結束日 23:59:59 只有 13 天多一點點，直接相減取整
     會算成 13 天，把 14 天的時段當成 13 天、15 天的時段誤認成 14 天 */
  const start = new Date(option.start_at);
  const end = new Date(option.end_at);
  const startDay = new Date(start.getFullYear(), start.getMonth(), start.getDate());
  const endDay = new Date(end.getFullYear(), end.getMonth(), end.getDate());
  return Math.max(Math.round((endDay - startDay) / 86_400_000) + 1, 1);
}

/* 與後端 _schedule_for_duration 同規則：長度剛好的優先，否則挑最長的較短時段 */
function pickScheduleForDuration(options, days) {
  if (!days || !options?.length) return null;
  const exact = options.find((option) => scheduleDays(option) === days);
  if (exact) return exact;
  const shorter = options.filter((option) => scheduleDays(option) < days);
  const pool = shorter.length ? shorter : options;
  const target = shorter.length ? Math.max(...pool.map(scheduleDays)) : Math.min(...pool.map(scheduleDays));
  return pool.find((option) => scheduleDays(option) === target);
}

/* 依畫面順序排列，送出時定位到第一個有問題的欄位 */
const FIELD_ORDER = [
  "hostname", "ostemplate", "template_id", "username", "password",
  "instances", "cores", "memory", "disk",
  "gpu_mapping_id", "start_at", "end_at", "reason",
];

function focusFirstError(formEl, errs) {
  const key = FIELD_ORDER.find((field) => errs[field]);
  if (!key || !formEl) return;
  const group = formEl.querySelector(`[data-field~="${key}"]`);
  focusInvalidField(group?.querySelector("input, select, textarea"));
}

/* ── Validation messages ── */
const MSG = {
  hostnameRequired: "RequestFormPage.msgHostnameRequired",
  hostnameInvalid:  "RequestFormPage.msgHostnameInvalid",
  passwordRequired: "RequestFormPage.msgPasswordRequired",
  passwordMinLen:   "RequestFormPage.msgPasswordMinLen",
  reasonRequired:   "RequestFormPage.msgReasonRequired",
  reasonMinLen:     "RequestFormPage.msgReasonMinLen",
  osRequired:       "RequestFormPage.msgOsRequired",
  gpuRequired:      "RequestFormPage.msgGpuRequired",
  usernameRequired: "RequestFormPage.msgUsernameRequired",
  startRequired:    "RequestFormPage.msgStartRequired",
  endRequired:      "RequestFormPage.msgEndRequired",
  endBeforeStart:   "RequestFormPage.msgEndBeforeStart",
  endInPast:        "RequestFormPage.msgEndInPast",
  scheduleOutOfRange: "RequestFormPage.msgScheduleOutOfRange",
};

export default function RequestFormPage({ onBack, className, initialPrefill = null }) {
  const { t } = useTranslation("personal");
  const { user }  = useAuth();
  const toast     = useToast();
  const isPrivileged = canTeachUser(user);
  const { setCompactFooter, registerRequestForm, registerSurface, reportRequestSubmission } =
    useContext(LayoutContext);
  useEffect(() => { setCompactFooter(true); return () => setCompactFooter(false); }, [setCompactFooter]);

  const [closing, setClosing]   = useState(false);

  /* 範本系統 2.0：LXC 可選範本，選了走克隆路徑（免映像檔）；清單見下方 API fetches */
  const [selectedTplId, setSelectedTplId] = useState("");

  /* Form state */
  const [resourceType, setResourceType] = useState("lxc");
  const [advisorDisabled, setAdvisorDisabled] = useState(false);
  /* 自動模式的統一作業系統選擇；選了 OS 即決定型別（advise 退為提示） */
  const [autoOsChoice, setAutoOsChoice]       = useState("");
  const [mode, setMode]                 = useState("scheduled");
  const [form, setForm] = useState({
    hostname:         "",
    ostemplate:       "",
    password:         "",
    template_id:      "",
    username:         "",
    cores:            2,
    memory:           2048,
    rootfs_size:      8,
    disk_size:        20,
    ...NO_GPU,
    start_at:         "",
    end_at:           "",
    immediate_no_end: true,
    /* 預約模式不設結束時間（無期限）：老師與管理員才有，照樣要管理員審核 */
    scheduled_no_end: false,
    reason:           "",
  });
  const [errors, setErrors]           = useState({});
  const [submitting, setSubmitting]   = useState(false);
  const [availabilityData, setAvailabilityData] = useState(null);
  /* availabilityData 是哪一組規格查出來的。面板重抓開始時通知 null 是
     非同步的，套用 AI 推薦同批改規格與待選天數時，待選天數的效果仍可能
     先看到舊資料；記下資料的 draftKey，效果才能自己判斷這份資料是否已過期。 */
  const [availabilityDataKey, setAvailabilityDataKey] = useState(null);
  const availabilityDraftKeyRef = useRef(null);
  function handleAvailabilityData(data) {
    if (data) {
      setAvailabilityData(data);
      setAvailabilityDataKey(availabilityDraftKeyRef.current);
    } else {
      setAvailabilityData(null);
      setAvailabilityDataKey(null);
    }
  }
  const scheduleBounds = useMemo(() => {
    const minimum = new Date();
    minimum.setSeconds(0, 0);
    const maximum = new Date(minimum);
    maximum.setDate(maximum.getDate() + 90);
    return {
      min: toDateTimeLocalValue(minimum),
      max: toDateTimeLocalValue(maximum),
    };
  }, []);

  /* AI 建議的 GPU：等可用清單就緒才敢寫進表單（見下方 effect） */
  const [pendingGpu, setPendingGpu]     = useState(null);
  /* AI 配置模式選的使用時間（天）：表單開啟前規劃的配置沒有時段，等可用日期載入後再挑 */
  const [pendingDuration, setPendingDuration] = useState(null);
  /* 套用過 AI 配置：無論是從別頁帶入還是表單開著時就地填入，都要在表單上標示出來 */
  const [aiPrefilled, setAiPrefilled] = useState(false);

  /* ── API fetches ──
     作業系統／範本來源清單走 TanStack Query（與教學環境編輯器、範本頁共用快取；表單開著時不輪詢）。
     任何一支首次載不到，下拉就會少選項而且看不出原因，所以在欄位下方顯示「載入失敗，重試」，
     重試只重抓還沒有資料的那幾支。
     單機母範本只供教師／管理員組裝環境或建立管理用資源；學生的一般申請仍可選擇平台提供的
     VM/LXC 基礎映像，但不讀取 VMTemplate 目錄，也不會取得直接克隆入口。學生／一般使用者只拿
     教師設為「全部可見」且已就緒的範本，規格由範本決定，送出後仍走一般審核流程。 */
  const lxcQuery = useLxcOsImagesQuery();
  const vmQuery = useVmOsTemplatesQuery();
  const sysTemplatesQuery = useTemplatesQuery({ enabled: isPrivileged, refetchInterval: false });
  const catalogQuery = useTemplateCatalogQuery({ enabled: !isPrivileged });
  const templateSourceQuery = isPrivileged ? sysTemplatesQuery : catalogQuery;
  /* 首次載入還沒有資料才算載入中／載入失敗；背景刷新失敗沿用上一份。
     首載失敗後切回視窗等重抓期間維持「載入失敗，重試」，不閃回載入中（見 useQueryView） */
  const lxcView = useQueryView(lxcQuery);
  const vmView = useQueryView(vmQuery);
  const sysTemplatesView = useQueryView(sysTemplatesQuery);
  const catalogView = useQueryView(catalogQuery);
  const templateSourceView = isPrivileged ? sysTemplatesView : catalogView;
  const osSources = [
    { query: lxcQuery, view: lxcView },
    { query: vmQuery, view: vmView },
    { query: templateSourceQuery, view: templateSourceView },
  ];

  const lxcTemplates = asArray(lxcQuery.data);
  const vmTemplates = asArray(vmQuery.data);
  /* 學生看到的是「全部可見」的應用範本目錄，不是完整母範本清單 */
  const catalog = isPrivileged ? EMPTY : asArray(catalogQuery.data?.data);
  const sysTemplates = useMemo(
    () => (isPrivileged ? asArray(sysTemplatesQuery.data) : catalogLxcTemplates(catalog)), // 快取存的是範本陣列（queries/templates.js）
    [isPrivileged, sysTemplatesQuery.data, catalog],
  );
  const lxcLoading = lxcView.loading;
  const vmLoading = vmView.loading;
  const sysTplLoading = templateSourceView.loading;
  const osSourceFailed = osSources.some(({ view }) => Boolean(view.error));
  const retryOsSources = () => {
    osSources.forEach(({ query, view }) => {
      if (query.data === undefined) view.retry();
    });
  };

  /* 申請一律是單台；範本只是「來源」，VM 或 LXC 由範本本身決定 */
  const catalogChoices = useMemo(
    () => catalog.map((item) => ({
      ...item,
      choice: item.resource_type === "lxc"
        ? `tpl:${item.id}`
        : `vm:${item.pve_vmid}`,
    })),
    [catalog],
  );

  /* VM 選項 = 應用範本目錄 + 平台基礎映像（後端已依角色過濾清單） */
  const catalogVmChoices = useMemo(
    () => catalog
      .filter((item) => item.resource_type !== "lxc")
      .map((item) => ({
        vmid: item.pve_vmid,
        name: item.name,
        node: item.node,
        is_windows: item.is_windows,
        cores: item.cores,
        memory_mb: item.memory_mb,
        disk_gb: item.disk_gb,
        catalog: true,
      })),
    [catalog],
  );
  const vmChoices = useMemo(
    () => [...catalogVmChoices, ...vmTemplates],
    [catalogVmChoices, vmTemplates],
  );

  const lxcSysTemplates = useMemo(
    () => sysTemplates.filter(
      (t) => t.resource_type === "lxc" && t.status === "ready" && t.pve_exists !== false,
    ),
    [sysTemplates],
  );
  const selectedTpl = lxcSysTemplates.find((t) => t.id === selectedTplId) || null;

  /* Windows 範本帳號由 cloudbase-init 固定（PVE 的 ciuser 對 Windows 無效），不開放自訂 */
  const selectedVmTemplate =
    vmChoices.find((t) => String(t.vmid) === String(form.template_id)) || null;
  const isWindowsVm = resourceType === "vm" && Boolean(selectedVmTemplate?.is_windows);

  /* Linux 帳號（cloud-init ciuser）命名政策：規則與檢查都來自後端，
     error 擋送出、warning 只提示。檢查失敗不擋（送單時後端會再驗一次）。 */
  const checksUsername = resourceType === "vm" && !isWindowsVm;
  /* 規則要檢查帳號時才抓，抓到就留著；載不到不擋（訊息退回預設長度） */
  const usernameRulesQuery = useUsernameRulesQuery({ enabled: checksUsername });
  const usernameRules = usernameRulesQuery.data ?? null;
  const [usernameCheck, setUsernameCheck] = useState({ username: "", violations: [] });
  useEffect(() => {
    const name = form.username;
    if (!checksUsername || !name) {
      setUsernameCheck({ username: name, violations: [] });
      return undefined;
    }
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => {
      PoliciesService.checkUsername(name, { signal: controller.signal })
        .then((res) => setUsernameCheck({ username: name, violations: res?.violations ?? [] }))
        .catch(() => {});
    }, USERNAME_CHECK_DEBOUNCE_MS);
    return () => {
      controller.abort();
      window.clearTimeout(timeoutId);
    };
  }, [checksUsername, form.username]);
  /* 結果對應的帳號已不是欄位目前的值（還在打字）就先不顯示 */
  const usernameViolations =
    checksUsername && usernameCheck.username === form.username ? usernameCheck.violations : [];
  const usernameHasPolicyError = usernameViolations.some((v) => v.severity === "error");
  function usernameViolationText(violation, name) {
    const effectiveName = name ?? form.username;
    const prefix = usernameRules?.reserved_prefixes?.find((p) => effectiveName.startsWith(p)) ?? "";
    return t(`common:UsernamePolicy.${violation.code}`, {
      name: effectiveName,
      prefix,
      min_length: usernameRules?.min_length ?? 1,
      max_length: usernameRules?.max_length ?? 32,
      defaultValue: violation.message,
    });
  }

  /* 目前選到的應用範本：帶入建議規格並顯示說明；規格仍可調整，
     但磁碟不得小於範本本身（克隆只能放大，後端會再守一次） */
  const selectedCatalogItem = useMemo(() => catalogChoices.find((item) => (
    item.resource_type === "lxc"
      ? resourceType === "lxc" && item.id === selectedTplId
      : resourceType === "vm" && String(item.pve_vmid) === String(form.template_id)
  )) ?? null, [catalogChoices, selectedTplId, form.template_id, resourceType]);

  /* 範本政策 requires_gpu：學生看目錄項目、老師看完整範本清單（以 PVE VMID 對應） */
  /* 範本的密碼平台設不了（沒有 cloud-init）：機器沿用範本內的密碼，表單不問、也不送密碼。
     其餘一律由申請人自訂；平台不保存這組密碼，忘記只能重設 */
  /* 老師／管理員的 VM 範本不在目錄裡：以 PVE VMID 對完整範本清單查 password_settable */
  const selectedSysVmTemplate = resourceType === "vm" && isPrivileged && form.template_id
    ? sysTemplates.find((t) => String(t.pve_vmid) === String(form.template_id)) ?? null
    : null;
  const keepsTemplatePassword =
    (selectedCatalogItem ?? selectedTpl)?.password_settable === false
    || selectedSysVmTemplate?.password_settable === false;

  /* 配額：滑桿最多只能拉到剩餘配額，超出的值自動壓回上限。
     載入失敗就維持原本的上限，送單時後端仍會擋。與配額卡共用快取，表單開著時不輪詢。 */
  const quotaQuery = useMyQuotaUsageQuery({ refetchInterval: false });
  const quotaUsage = quotaQuery.data ?? null;
  const quotaLeft = useMemo(() => quotaRemaining(quotaUsage), [quotaUsage]);
  const isLxcForm = resourceType === "lxc";
  const diskKey = isLxcForm ? "rootfs_size" : "disk_size";
  // 選了範本時磁碟下限為範本自身大小（克隆後只能放大，不能縮小）；
  // 範本若大於 500 上限，上限跟著放寬——克隆機天生就是範本大小
  const diskMin = isLxcForm
    ? (selectedTpl?.default_disk || 8)
    : (selectedVmTemplate?.disk_gb || 20);
  const coresRange = sliderRange({ min: 1, max: 8, remaining: quotaLeft.cores });
  const memoryRange = sliderRange({
    min: 512, max: 32768, step: 512, remaining: quotaLeft.memoryMb,
  });
  const diskRange = sliderRange({
    min: diskMin, max: Math.max(500, diskMin), remaining: quotaLeft.diskGb,
  });
  const instancesShort = quotaLeft.instances === 0;
  const quotaShortMessage = (kind) => {
    if (kind === "cores" && coresRange.short) {
      return t("RequestFormPage.quotaShortCores", { left: quotaLeft.cores, min: coresRange.min });
    }
    if (kind === "memory" && memoryRange.short) {
      return t("RequestFormPage.quotaShortMemory", {
        left: (quotaLeft.memoryMb / 1024).toFixed(1), min: (memoryRange.min / 1024).toFixed(1),
      });
    }
    if (kind === "disk" && diskRange.short) {
      return t("RequestFormPage.quotaShortDisk", { left: quotaLeft.diskGb, min: diskRange.min });
    }
    return "";
  };
  /* 欄位值進表單後統一定稿：配額壓低上限時往下壓，低於範本下限時抬上來，
     並對齊步進——範本預設記憶體（例如 1000 MB）或 AI 帶入的值不一定是 512 的倍數，
     不對齊的話 GB 數字框會顯示 0.9765625 之類的小數，被瀏覽器原生 step 檢查
     判定無效，整張表單就送不出去。 */
  useEffect(() => {
    setForm((prev) => {
      const next = {
        cores: snapToRange(prev.cores, { ...coresRange, step: 1 }),
        memory: snapToRange(prev.memory, { ...memoryRange, step: 512 }),
        [diskKey]: snapToRange(prev[diskKey], { ...diskRange, step: 1 }),
      };
      const changed = Object.keys(next).some((key) => next[key] !== prev[key]);
      return changed ? { ...prev, ...next } : prev;
    });
  }, [
    form.cores, form.memory, form[diskKey], diskKey,
    coresRange.min, coresRange.max, memoryRange.min, memoryRange.max, diskRange.min, diskRange.max,
  ]); // eslint-disable-line react-hooks/exhaustive-deps

  const selectedTemplateRequiresGpu = useMemo(() => {
    if (resourceType !== "vm" || !form.template_id) return false;
    if (selectedCatalogItem?.requires_gpu) return true;
    const tpl = sysTemplates.find((t) => String(t.pve_vmid) === String(form.template_id));
    return Boolean(tpl?.requires_gpu);
  }, [resourceType, form.template_id, selectedCatalogItem, sysTemplates]);

  /* 是否已完成作業系統選擇（型別確定後，帳密欄位才顯示） */
  const osChosen = resourceType === "vm"
    ? Boolean(form.template_id)
    : Boolean(selectedTplId || form.ostemplate);

  /* 所選作業系統是否標記需要 GPU（範本名稱 / 映像檔名結尾 -GPU） */
  const selectedOsNeedsGpu = useMemo(() => {
    if (resourceType === "vm") {
      const tpl = vmChoices.find((t) => String(t.vmid) === String(form.template_id));
      return tpl ? osNameNeedsGpu(tpl.name) : false;
    }
    if (selectedTplId) {
      const tpl = lxcSysTemplates.find((t) => t.id === selectedTplId);
      return tpl ? osNameNeedsGpu(tpl.name) : false;
    }
    return form.ostemplate ? parseLxcImage(form.ostemplate).needsGpu : false;
  }, [resourceType, vmChoices, form.template_id, selectedTplId, lxcSysTemplates, form.ostemplate]);
  /* GPU 區塊只在需要時出現：作業系統名稱標 -GPU，或範本政策要求 GPU */
  const gpuNeeded = selectedOsNeedsGpu || selectedTemplateRequiresGpu;
  const canLoadGpu = resourceType === "vm" && gpuNeeded;
  /* 範本所在節點：GPU 不可跨 PVE 連線（叢集），只顯示與範本同叢集的 GPU */
  const selectedTemplateNode = selectedVmTemplate?.node || "";
  /* 預約模式的無期限申請：只有開始時間，從那時起一直佔用資源（form.end_at 留著不送） */
  const openEnded = mode === "scheduled" && isPrivileged && Boolean(form.scheduled_no_end);
  /* 立即模式的開始時間是送出當下：取整到分鐘只算一次，查詢 key 才不會每次 render 都變 */
  const immediateStartAt = useMemo(() => {
    const now = new Date();
    now.setSeconds(0, 0);
    return now.toISOString();
  }, []);
  const immediateOpenEnded = mode === "immediate" && Boolean(form.immediate_no_end);
  /* 立即模式的機器從現在佔到結束時間或無期限，查詢 GPU 時也要帶這個時段，
     否則後續申請的預約不會反映在可用數量裡。結束時間還沒晚於開始時間時
     （鍵盤逐位輸入年份的中間值）視為還沒選好，不帶時段查詢也不清選擇 */
  const endAfterStart = (endAt, startAt) => {
    if (!endAt || !startAt) return false;
    const end = new Date(endAt).getTime();
    const start = new Date(startAt).getTime();
    return !Number.isNaN(end) && !Number.isNaN(start) && end > start;
  };
  const gpuWindowReady = mode === "scheduled"
    ? Boolean(form.start_at && (openEnded || (form.end_at && endAfterStart(form.end_at, form.start_at))))
    : immediateOpenEnded || endAfterStart(form.end_at, immediateStartAt);
  /* GPU 可用清單與送出前複查共用：這個時段要帶給後端的參數 */
  const gpuWindowParams = openEnded || immediateOpenEnded
    ? { startAt: openEnded ? form.start_at : immediateStartAt, openEnded: true }
    : { startAt: mode === "immediate" ? immediateStartAt : form.start_at, endAt: form.end_at };
  /* GPU 可用清單走 TanStack Query：gpuRequest 是防抖後「真的要查」的那組參數（見下方 effect），
     查回來的清單對應 gpuRequest.key。查詢失敗照舊當成沒有可用的 GPU。 */
  const [gpuRequest, setGpuRequest] = useState(null);
  const activeGpuRequest = canLoadGpu ? gpuRequest : null;
  const gpuQuery = useGpuOptionsQuery(activeGpuRequest?.params, { enabled: activeGpuRequest != null });
  const gpuCache = useGpuCacheUpdater();
  const gpuOptions = activeGpuRequest ? asArray(gpuQuery.data) : EMPTY;
  const usableGpuOptions = gpuOptions.filter((gpu) => gpuUsable(gpu));
  const gpuLoading = activeGpuRequest != null && gpuQuery.isFetching;
  const gpuOptionsKey = activeGpuRequest && !gpuQuery.isFetching
    && (gpuQuery.data !== undefined || gpuQuery.isError)
    ? activeGpuRequest.key
    : "";
  /* 清單還沒回來、或選到的卡不在清單裡時是 null */
  const selectedGpu = (form.gpu_mapping_id
    && gpuOptions.find((g) => g.mapping_id === form.gpu_mapping_id)) || null;
  const selectedGpuProfiles = selectedGpu?.profiles ?? EMPTY;
  const selectedProfile = selectedGpuProfiles.find((p) => p.mdev_type === form.gpu_mdev_profile);

  const smallestCreatableProfile = useMemo(() => {
    const creatable = selectedGpuProfiles.filter((p) => p.creatable && p.vram_mb > 0);
    if (creatable.length === 0) return null;
    return creatable.reduce((min, p) => (p.vram_mb < min.vram_mb ? p : min));
  }, [selectedGpuProfiles]);

  /* 規格下拉顯示的一律是表單裡的值，預設（最小可用規格）也要真的寫進表單，送出時才帶得到。
     表單帶入的預設在新的清單裡建不出來時，改帶當下最小的；使用者自己選的不替他換
     （由下面檢查選擇是否仍可用的 effect 清掉）。直通卡不帶規格。清單還沒回來時不動。 */
  let gpuProfileToKeep = form.gpu_mdev_profile;
  if (selectedGpu && !isMdevGpu(selectedGpu)) {
    gpuProfileToKeep = "";
  } else if (
    selectedGpu && !form.gpu_profile_picked && gpuUsable(selectedGpu)
    && !gpuChoiceValid(selectedGpu, form.gpu_mdev_profile)
  ) {
    gpuProfileToKeep = smallestCreatableProfile?.mdev_type ?? "";
  }
  useEffect(() => {
    if (gpuProfileToKeep === form.gpu_mdev_profile) return;
    setForm((prev) => ({ ...prev, gpu_mdev_profile: gpuProfileToKeep, gpu_profile_picked: false }));
  }, [gpuProfileToKeep, form.gpu_mdev_profile]);

  const gpuOptionsRequestKey = canLoadGpu
    ? `${mode}|${gpuWindowReady ? (mode === "immediate" ? immediateStartAt : form.start_at) : ""}|${gpuWindowReady ? ((openEnded || immediateOpenEnded) ? "open-ended" : form.end_at) : ""}|${selectedTemplateNode}`
    : "";

  useEffect(() => {
    if ((resourceType !== "vm" || !gpuNeeded) && form.gpu_mapping_id) {
      setForm((prev) => ({ ...prev, ...NO_GPU }));
    }
  }, [resourceType, gpuNeeded, form.gpu_mapping_id]);

  /* 時段還在調整時先防抖再查；查詢本身（取消過期請求、快取）交給 TanStack Query */
  useEffect(() => {
    if (!canLoadGpu) {
      setGpuRequest(null);
      return undefined;
    }
    const request = {
      key: gpuOptionsRequestKey,
      params: {
        ...(gpuWindowReady ? gpuWindowParams : {}),
        ...(selectedTemplateNode ? { node: selectedTemplateNode } : {}),
      },
    };
    const timeoutId = window.setTimeout(() => {
      setGpuRequest((prev) => (prev?.key === request.key ? prev : request));
    }, gpuWindowReady && (mode === "scheduled" || !immediateOpenEnded) ? GPU_OPTIONS_DEBOUNCE_MS : 0);
    return () => window.clearTimeout(timeoutId);
  }, [canLoadGpu, form.start_at, form.end_at, gpuOptionsRequestKey, gpuWindowReady, openEnded, immediateOpenEnded, selectedTemplateNode]);

  /* ── Helpers ── */
  useEffect(() => {
    if (resourceType !== "vm" || !form.gpu_mapping_id) return;
    if (!canLoadGpu) return;
    if (!gpuWindowReady) return;
    if (gpuLoading) return;
    /* 查詢失敗時清單是空的，那不是「選到的卡不可用了」，不能清掉選擇 */
    if (gpuQuery.isError) return;
    if (gpuOptionsKey !== gpuOptionsRequestKey) return;
    /* 預設帶入的規格建不出來時只換規格、不清掉整張卡（見上面帶入預設規格的 effect） */
    if (!selectedGpu || !gpuUsable(selectedGpu, form.gpu_profile_picked ? form.gpu_mdev_profile : "")) {
      setForm((prev) => ({ ...prev, ...NO_GPU }));
    }
  }, [
    canLoadGpu,
    gpuWindowReady,
    mode,
    resourceType,
    form.gpu_mapping_id,
    form.gpu_mdev_profile,
    form.gpu_profile_picked,
    gpuLoading,
    gpuQuery.isError,
    selectedGpu,
    gpuOptionsKey,
    gpuOptionsRequestKey,
  ]);

  /* ── 自動判斷：依申請原因/規格即時呼叫 advise，靜默切換建議型別（不顯示提示框） ── */
  useEffect(() => {
    if (advisorDisabled) return undefined;
    const reasonText = form.reason.trim();
    if (!reasonText && !form.gpu_mapping_id) return undefined;
    let cancelled = false;
    const timeoutId = window.setTimeout(() => {
      VmRequestsService.advise({
        reason: reasonText || null,
        cores: Number(form.cores) || null,
        memory: Number(form.memory) || null,
        gpu_mapping_id: form.gpu_mapping_id || null,
      })
        .then((res) => {
          if (cancelled) return;
          /* 已選作業系統時型別由 OS 決定，advise 結果不套用 */
          if (!autoOsChoice) setResourceType(res.resource_type);
        })
        .catch((err) => {
          if (cancelled) return;
          /* 管理員停用 advisor 時後端回 400：退回手動 */
          if (err?.status === 400) setAdvisorDisabled(true);
        });
    }, ADVISE_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timeoutId);
    };
  }, [advisorDisabled, autoOsChoice, form.reason, form.cores, form.memory, form.gpu_mapping_id]);

  function set(key, val) {
    setForm((prev) => ({ ...prev, [key]: val }));
    if (errors[key]) setErrors((prev) => ({ ...prev, [key]: "" }));
  }


  const recommendationContext = useMemo(() => ({
    resource_type: resourceType,
    mode,
    hostname: form.hostname || null,
    reason: form.reason || null,
    lxc_os_image: resourceType === "lxc" ? form.ostemplate || null : null,
    /* 選了容器應用範本時 ostemplate 會被清空，送出範本的 PVE VMID，
       後端才留得住使用者已選的範本，不必靠對話裡的名稱猜 */
    lxc_template_id: resourceType === "lxc" && selectedTpl?.pve_vmid
      ? Number(selectedTpl.pve_vmid)
      : null,
    vm_template_id: resourceType === "vm" && form.template_id ? Number(form.template_id) : null,
    cores: Number(form.cores) || null,
    memory_mb: Number(form.memory) || null,
    disk_gb: Number(resourceType === "vm" ? form.disk_size : form.rootfs_size) || null,
    storage: "local-lvm",
    start_at: form.start_at || null,
    end_at: openEnded ? null : form.end_at || null,
    immediate_no_end: Boolean(form.immediate_no_end),
    selected_gpu_mapping_id: form.gpu_mapping_id || null,
    gpu_options: gpuOptions,
    schedule_options: buildAiScheduleOptions(availabilityData),
    lxc_os_options: lxcTemplates.map((template) => ({
      value: template.volid,
      label: formatOstemplate(template.volid),
    })),
    vm_os_options: vmChoices.map((template) => ({
      template_id: Number(template.vmid),
      label: template.name || String(template.vmid),
      node: template.node || "",
    })),
    /* 應用範本的候選由後端提供，前端不送，避免候選清單可被偽造 */
    resource_options_from_client: true,
  }), [resourceType, mode, form, openEnded, gpuOptions, availabilityData, lxcTemplates, vmChoices, selectedTpl]);

  function applyAiPrefill(prefill) {
    if (!prefill) return;
    /* 就地填入與從別頁帶入走同一條路徑：兩種都要在表單上標示「由 AI 預填」 */
    setAiPrefilled(true);
    const nextResourceType = prefill.resource_type === "vm" ? "vm" : "lxc";
    setResourceType(nextResourceType);
    setPendingGpu(
      nextResourceType === "vm" && prefill.gpu_mapping_id
        ? String(prefill.gpu_mapping_id)
        : null,
    );
    /* AI 選了容器應用範本時給的是 PVE VMID，要換回範本的 id：
       學生看目錄、老師／管理員看完整範本清單，兩邊都以 pve_vmid 對應 */
    const lxcPick = nextResourceType === "lxc" && prefill.lxc_template_id
      ? (isPrivileged
        ? lxcSysTemplates.find((item) => String(item.pve_vmid) === String(prefill.lxc_template_id)) ?? null
        : catalogChoices.find((item) => (
          item.resource_type === "lxc"
            && String(item.pve_vmid) === String(prefill.lxc_template_id)
        )) ?? null)
      : null;
    /* 帶了範本卻對不到：不沿用舊映像檔，ostemplate 一併清空並在下面提示 */
    const lxcTemplateUnmatched = nextResourceType === "lxc" && Boolean(prefill.lxc_template_id) && !lxcPick;
    if (nextResourceType === "vm") {
      setAutoOsChoice(prefill.vm_template_id ? `vm:${prefill.vm_template_id}` : "");
    } else if (lxcPick) {
      setAutoOsChoice(`tpl:${lxcPick.id}`);
    } else if (!lxcTemplateUnmatched) {
      setAutoOsChoice(prefill.lxc_os_image ? `img:${prefill.lxc_os_image}` : "");
    } else {
      setAutoOsChoice("");
    }
    let nextMode = mode;
    if (isPrivileged && (prefill.mode === "scheduled" || prefill.mode === "immediate")) {
      nextMode = prefill.mode;
    } else if (!isPrivileged) {
      nextMode = "scheduled";
    }
    setMode(nextMode);
    setPendingDuration(
      nextMode === "scheduled" && !prefill.start_at && !prefill.end_at && prefill.duration_days
        ? Number(prefill.duration_days)
        : null,
    );

    if (nextResourceType !== "lxc") setSelectedTplId("");
    else setSelectedTplId(lxcPick ? lxcPick.id : "");

    setForm((prev) => {
      const disk = Number(prefill.disk_gb || 0);
      return {
        ...prev,
        hostname: prefill.hostname ? normalizeHostname(prefill.hostname) : prev.hostname,
        /* 換型別時清掉另一種來源的欄位：留在舊型別的 template_id 會讓目錄項目
           誤判成還選著舊範本，ostemplate 殘留則會被下一次的 LXC 預填誤用 */
        ostemplate: nextResourceType === "lxc"
          ? (lxcPick || lxcTemplateUnmatched ? "" : (prefill.lxc_os_image || prev.ostemplate))
          : "",
        template_id: nextResourceType === "vm" && prefill.vm_template_id
          ? String(prefill.vm_template_id)
          : nextResourceType === "lxc" ? "" : prev.template_id,
        cores: prefill.cores ? Number(prefill.cores) : prev.cores,
        memory: prefill.memory_mb ? Number(prefill.memory_mb) : prev.memory,
        rootfs_size: nextResourceType === "lxc" && disk
          ? Math.max(8, disk)
          : prev.rootfs_size,
        disk_size: nextResourceType === "vm" && disk
          ? Math.max(20, disk)
          : prev.disk_size,
        /* GPU 由 pendingGpu 那支 effect 在可用清單就緒後才寫入；這裡先留空，
           免得寫進去又被清單檢查清掉，使用者以為填好了其實沒有。
           規格一起清：上一張卡的規格不能套到新的卡。 */
        ...NO_GPU,
        start_at: prefill.start_at
          ? startAtNotBeforeNow(fromDateInputValue(toDateInputValue(prefill.start_at)))
          : prev.start_at,
        end_at: prefill.end_at
          ? fromDateInputValue(toDateInputValue(prefill.end_at), true)
          : prev.end_at,
        immediate_no_end: typeof prefill.immediate_no_end === "boolean"
          ? prefill.immediate_no_end
          : prev.immediate_no_end,
        /* 預填帶了期限就取消「無期限」：否則結束時間寫進去卻不生效，送出時只帶開始時間。
           沒帶期限時保留使用者原本的勾選 */
        scheduled_no_end: nextMode === "scheduled" && (prefill.end_at || prefill.duration_days)
          ? false
          : prev.scheduled_no_end,
        reason: prefill.reason || prev.reason,
      };
    });
    setErrors({});
    if (lxcTemplateUnmatched) {
      toast.error(t("RequestFormPage.aiLxcTemplateUnavailable"));
    } else {
      toast.success(
        nextResourceType === "vm"
          ? t("RequestFormPage.aiPrefillAppliedVm")
          : t("RequestFormPage.aiPrefillAppliedLxc"),
      );
    }
  }

  /* GPU 不能跟其他欄位一起寫進去：可用清單要等「作業系統確定是 GPU 版」加上
     「時段選好」之後才非同步載入，先寫會被清單載入後的檢查清掉。所以先記著，
     等清單就緒再套；真的套不上就講出來，不要安靜地把它丟掉。 */
  useEffect(() => {
    if (!pendingGpu) return;
    /* VM 映像與範本清單還在載入時 gpuNeeded 還算不出來：先等，不要誤判成不是 GPU 版就丟掉建議 */
    if (vmLoading || sysTplLoading) return;
    if (resourceType !== "vm") { setPendingGpu(null); return; }
    /* 與 GPU 區塊的顯示條件同一個：名稱標 -GPU，或範本政策要求 GPU */
    if (!gpuNeeded) {
      setPendingGpu(null);
      toast.error(t("RequestFormPage.aiGpuOsMismatch"));
      return;
    }
    if (!gpuWindowReady) return;   // 等使用者把時段選完
    if (gpuLoading) return;
    if (gpuOptionsKey !== gpuOptionsRequestKey) return;    // 等這個時段的清單回來

    const match = gpuOptions.find((gpu) => gpu.mapping_id === pendingGpu);
    if (match && gpuUsable(match)) {
      setForm((prev) => ({ ...prev, ...NO_GPU, gpu_mapping_id: pendingGpu }));
    } else {
      toast.error(t("RequestFormPage.aiGpuUnavailable"));
    }
    setPendingGpu(null);
  }, [
    pendingGpu, resourceType, gpuNeeded, mode, gpuWindowReady,
    gpuLoading, gpuOptions, gpuOptionsKey, gpuOptionsRequestKey, toast,
    vmLoading, sysTplLoading,
  ]);

  /* 給月曆的規格與 draftKey（與面板內算的公式相同，字串要對得上）：
     套用 AI 推薦時規格與待選天數同批更新，面板的作廢通知還沒送到，
     效果就可能先用舊規格的資料挑完。效果只在資料對應目前規格時才挑，
     挑不到就保留 pendingDuration，等新資料回來再挑一次。 */
  const availabilityDraft = {
    resource_type: resourceType,
    cores: form.cores,
    memory: form.memory,
    ...(resourceType === "lxc"
      ? {
          rootfs_size: form.rootfs_size,
          /* 模板節點約束：帶 template_id，讓行事曆只推薦範本所屬連線的節點 */
          ostemplate: !selectedTplId && form.ostemplate ? form.ostemplate : undefined,
          ...(selectedTpl ? { template_id: selectedTpl.pve_vmid } : {}),
        }
      : {
          disk_size: form.disk_size,
          template_id: form.template_id ? Number(form.template_id) : undefined,
        }),
    gpu_required: resourceType === "vm" && form.gpu_mapping_id ? 1 : 0,
    gpu_mapping_id: resourceType === "vm" && form.gpu_mapping_id
      ? form.gpu_mapping_id
      : undefined,
    gpu_mdev_profile: resourceType === "vm" && form.gpu_mapping_id && form.gpu_mdev_profile
      ? form.gpu_mdev_profile
      : undefined,
  };
  const availabilityDraftKey = `${availabilityDraft.resource_type}|${availabilityDraft.cores}|${availabilityDraft.memory}|${availabilityDraft.disk_size ?? ""}|${availabilityDraft.rootfs_size ?? ""}|${availabilityDraft.gpu_required ?? 0}|${availabilityDraft.gpu_mapping_id ?? ""}|${availabilityDraft.gpu_mdev_profile ?? ""}|${availabilityDraft.ostemplate ?? ""}|${availabilityDraft.template_id ?? ""}`;
  availabilityDraftKeyRef.current = availabilityDraftKey;

  /* 使用者這段時間自己選了日期就不覆蓋 */
  useEffect(() => {
    if (!pendingDuration || !availabilityData) return;
    if (availabilityDataKey !== availabilityDraftKey) return;
    const picked = pickScheduleForDuration(buildAiScheduleOptions(availabilityData), pendingDuration);
    setPendingDuration(null);
    if (!picked) return;
    setForm((prev) => (prev.start_at || prev.end_at
      ? prev
      : { ...prev, start_at: picked.start_at, end_at: picked.end_at, scheduled_no_end: false }));
  }, [pendingDuration, availabilityData, availabilityDataKey, availabilityDraftKey]);

  /* AI 助手在別的頁面談完需求後，會帶著推薦配置導到這裡。等候選清單載入完再套用，
     否則 LXC 應用範本會對不到目錄項目而退回成映像檔。 */
  const appliedPrefillRef = useRef(null);
  useEffect(() => {
    /* VM 映像清單要等才套用：清單沒回來時 GPU 建議會被誤判成作業系統不是 GPU 版而丟掉 */
    if (!initialPrefill || sysTplLoading || vmLoading || lxcLoading) return;
    // 比對物件本身而不是布林旗標：助手再規劃一次帶新的配置過來時要能重新套用
    if (appliedPrefillRef.current === initialPrefill) return;
    appliedPrefillRef.current = initialPrefill;
    applyAiPrefill(initialPrefill);
  }, [initialPrefill, sysTplLoading, vmLoading, lxcLoading]); // eslint-disable-line react-hooks/exhaustive-deps

  /* 把自己交給 AI 助手：它就地把欄位填好，並且拿得到這張表單當下的真實候選
     （這個時段的 GPU、可用時段、作業系統清單）。用 ref 轉一手，
     註冊一次就好，不必每次 render 重註冊，也不會抓到過期的閉包。 */
  const applyPrefillRef = useRef(applyAiPrefill);
  const contextRef = useRef(recommendationContext);
  applyPrefillRef.current = applyAiPrefill;
  contextRef.current = recommendationContext;
  useEffect(() => {
    if (!registerRequestForm) return undefined;
    registerRequestForm({
      applyPrefill: (prefill) => applyPrefillRef.current(prefill),
      getContext: () => contextRef.current,
    });
    return () => registerRequestForm(null);
  }, [registerRequestForm]);

  /* 畫面說明用的動態狀態：欄位當下的值與驗證錯誤。欄位的「意義」不在這裡——
     label、說明與限制一律由後端的 surface 定義提供，這裡只回答「填了什麼」。 */
  const surfaceState = () => ({
    "request.hostname": { value: form.hostname, error: errors.hostname ?? null },
    "request.os": {
      value: resourceType === "vm" ? form.template_id : (selectedTplId || form.ostemplate),
      error: errors.template_id ?? errors.ostemplate ?? null,
    },
    "request.username": {
      value: form.username,
      error:
        errors.username
        ?? (usernameHasPolicyError
          ? usernameViolationText(usernameViolations.find((v) => v.severity === "error"))
          : null),
    },
    /* 密碼本身不離開瀏覽器：助手只需要知道有沒有填、有沒有驗證錯誤 */
    "request.password": { value: form.password ? "filled" : "", error: errors.password ?? null },
    "request.cores": { value: String(form.cores ?? "") },
    "request.memory": { value: String(form.memory ?? "") },
    "request.disk": {
      value: String(
        (resourceType === "lxc" ? form.rootfs_size : form.disk_size) ?? "",
      ),
    },
    "request.gpu": {
      value: form.gpu_mapping_id,
      error: errors.gpu_mapping_id ?? null,
    },
    "request.vgpu": { value: form.gpu_mdev_profile },
    "request.mode": { value: mode },
    "request.start_at": { value: form.start_at, error: errors.start_at ?? null },
    "request.end_at": { value: form.end_at, error: errors.end_at ?? null },
    "request.reason": { value: form.reason, error: errors.reason ?? null },
    /* 送出鈕沒有被驗證停用——這張表單是按下去才驗證的。只有送出中才是真的停用，
       據實回報，否則助手會解釋一個不存在的停用原因。 */
    "request.submit": { disabled: submitting },
  });
  const surfaceStateRef = useRef(surfaceState);
  surfaceStateRef.current = surfaceState;

  useEffect(() => {
    if (!registerSurface) return undefined;
    registerSurface("request-form", {
      getState: () => surfaceStateRef.current(),
    });
    return () => registerSurface("request-form", null);
  }, [registerSurface]);

  /* 填了一半就離開會整張丟掉：點側欄、站內連結、返回、取消或重新整理都先問一次。
     規格會隨配額與範本自動調整，所以只動過規格不算填過。 */
  const unsaved = useUnsavedChangesOptional();
  const hasDraft = aiPrefilled || osChosen || Boolean(
    form.hostname.trim() || form.reason.trim() || form.username || form.password
    || form.start_at || form.end_at,
  );
  useEffect(() => {
    unsaved?.setDirty(hasDraft);
    return () => unsaved?.setDirty(false);
  }, [hasDraft, unsaved]);

  function closeForm() {
    unsaved?.setDirty(false);
    setClosing(true);
    setTimeout(onBack, 180);
  }

  async function handleBack() {
    if (unsaved && !(await unsaved.confirmLeave())) return;
    closeForm();
  }

  /* ── Validation ── */
  function validate(currentUsernameViolations = usernameViolations) {
    const errs = {};
    const hostnameRegex = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?$/;

    if (!form.hostname.trim())          errs.hostname = t(MSG.hostnameRequired);
    else if (!hostnameRegex.test(form.hostname)) errs.hostname = t(MSG.hostnameInvalid);

    if (!keepsTemplatePassword) {
      if (!form.password)                 errs.password = t(MSG.passwordRequired);
      else if (form.password.length < 8)  errs.password = t(MSG.passwordMinLen);
      /* Windows 會拒絕不合複雜度的密碼，機器開得起來卻登不進去 */
      else if (isWindowsVm && windowsPasswordIssues(form.password).length > 0)
        errs.password = t("PasswordRules.notMet", { ns: "common" });
    }

    if (!form.reason.trim())            errs.reason = t(MSG.reasonRequired);
    else if (form.reason.trim().length < 10) errs.reason = t(MSG.reasonMinLen);

    if (resourceType === "lxc" && !selectedTplId && !form.ostemplate)
      errs.ostemplate = t(MSG.osRequired);
    if (resourceType === "vm") {
      if (!form.template_id)            errs.template_id = t(MSG.osRequired);
      if (!isWindowsVm && !form.username.trim()) errs.username = t(MSG.usernameRequired);
      else if (!isWindowsVm && currentUsernameViolations.some((v) => v.severity === "error"))
        errs.username = t("RequestFormPage.msgUsernamePolicy");
      if (gpuNeeded && !form.gpu_mapping_id) errs.gpu_mapping_id = t(MSG.gpuRequired);
      else if (selectedGpu && !gpuChoiceValid(selectedGpu, form.gpu_mdev_profile)) {
        errs.gpu_mapping_id = t("RequestFormPage.gpuNoLongerAvailable");
      }
    }

    /* 剩餘配額不夠開這台：送出去後端一定擋，先在表單上講清楚 */
    if (instancesShort) errs.instances = t("RequestFormPage.quotaShortInstances");
    for (const kind of ["cores", "memory", "disk"]) {
      const message = quotaShortMessage(kind);
      if (message) errs[kind] = message;
    }

    if (mode === "scheduled") {
      if (!form.start_at) errs.start_at = t(MSG.startRequired);
      const maximum = new Date(scheduleBounds.max);
      if (form.start_at && new Date(form.start_at) > maximum)
        errs.start_at = t(MSG.scheduleOutOfRange);
      /* 無期限的申請沒有結束時間可以驗 */
      if (!openEnded) {
        if (!form.end_at) errs.end_at = t(MSG.endRequired);
        if (form.start_at && form.end_at && new Date(form.start_at) >= new Date(form.end_at))
          errs.end_at = t(MSG.endBeforeStart);
        if (form.end_at && new Date(form.end_at) > maximum)
          errs.end_at = t(MSG.scheduleOutOfRange);
      }
    }
    if (mode === "immediate" && !form.immediate_no_end) {
      /* 取消無期限卻沒填結束時間時，後端會把沒帶 end_at 解讀成無期限 */
      if (!form.end_at) errs.end_at = t(MSG.endRequired);
      else if (new Date(form.end_at) <= new Date()) errs.end_at = t(MSG.endInPast);
    }
    return errs;
  }

  /* ── Submit ── */
  async function handleSubmit(e) {
    e.preventDefault();
    const formEl = e.currentTarget;
    /* 下面補查帳號要等網路：先把送出鈕鎖住，連按兩下才不會送出兩張一樣的申請 */
    setSubmitting(true);
    /* 打完帳號立刻送出時即時檢查可能還沒回來：先補查一次再驗證 */
    let currentUsernameViolations = usernameViolations;
    if (checksUsername && form.username && usernameCheck.username !== form.username) {
      try {
        const res = await PoliciesService.checkUsername(form.username);
        currentUsernameViolations = res?.violations ?? [];
        setUsernameCheck({ username: form.username, violations: currentUsernameViolations });
      } catch {
        /* 查不到就交給後端：送單時 schema 會再驗一次 */
      }
    }
    const errs = validate(currentUsernameViolations);
    if (Object.keys(errs).length > 0) {
      setSubmitting(false);
      setErrors(errs);
      focusFirstError(formEl, errs);
      return;
    }

    try {
      /* 送出前再確認一次選定的 GPU 在申請時段內仍可用 */
      const selectedGpuId = form.gpu_mapping_id?.trim();
      if (resourceType === "vm" && selectedGpuId) {
        const params = {
          ...(gpuWindowReady ? gpuWindowParams : {}),
          ...(selectedTemplateNode ? { node: selectedTemplateNode } : {}),
        };
        const latestOptions = await GpuService.listOptions(params);
        const latestGpu = latestOptions.find((g) => g.mapping_id === selectedGpuId);
        /* 用畫面上那個規格檢查，建不出來就擋下，不偷換成別的規格送出 */
        if (!gpuChoiceValid(latestGpu, form.gpu_mdev_profile)) {
          toast.error(t("RequestFormPage.gpuNoLongerAvailable"));
          /* 畫面上的清單已經過期：重抓，才看得到現在還能選什麼 */
          gpuCache.invalidate();
          setSubmitting(false);
          return;
        }
      }

      if (mode === "scheduled") {
        const windowAvailability = await VmRequestAvailabilityService.windowAvailability({
          resource_type: resourceType,
          cores: form.cores,
          memory: form.memory,
          ...(resourceType === "lxc"
            ? {
                rootfs_size: form.rootfs_size,
                ostemplate: !selectedTplId && form.ostemplate ? form.ostemplate : undefined,
                /* LXC 克隆只能放在範本所屬的 PVE 連線：不帶 template_id 時後端會把所有連線都算進去 */
                ...(selectedTpl ? { template_id: selectedTpl.pve_vmid } : {}),
              }
            : {
                disk_size: form.disk_size,
                template_id: form.template_id ? Number(form.template_id) : undefined,
              }),
          gpu_required: selectedGpuId ? 1 : 0,
          gpu_mapping_id: selectedGpuId || undefined,
          gpu_mdev_profile: selectedGpuId && form.gpu_mdev_profile
            ? form.gpu_mdev_profile
            : undefined,
          start_at: form.start_at,
          /* 無期限：不帶結束時間，後端從開始時間起一直算 */
          ...(openEnded ? {} : { end_at: form.end_at }),
          mode: "scheduled",
        });

        if (windowAvailability?.feasible === false) {
          toast.error(
            windowAvailability.reason ||
            windowAvailability.summary ||
            t("RequestFormPage.windowInsufficientResources"),
          );
          setSubmitting(false);
          return;
        }
      }

      const body = {
        resource_type: resourceType,
        requested_mode: advisorDisabled ? "manual" : "auto",
        mode,
        hostname:  form.hostname,
        password:  keepsTemplatePassword ? null : form.password,
        cores:     form.cores,
        memory:    form.memory,
        reason:    form.reason.trim(),
        storage:   "local-lvm",
        ...(resourceType === "lxc"
          ? {
              rootfs_size: form.rootfs_size,
              ...(selectedTpl
                ? {
                    /* 範本系統克隆路徑：帶 PVE VMID，免映像檔 */
                    template_id: selectedTpl.pve_vmid,
                    os_info: stripGpuMarker(selectedTpl.name),
                  }
                : {
                    ostemplate: form.ostemplate,
                    os_info: form.ostemplate ? formatOstemplate(form.ostemplate) : null,
                  }),
            }
          : {
              template_id: Number(form.template_id),
              ...(isWindowsVm ? {} : { username: form.username }),
              disk_size: form.disk_size,
              os_info:
                stripGpuMarker(
                  vmChoices.find((t) => String(t.vmid) === String(form.template_id))?.name ?? "",
                ) || null,
            }),
        ...(selectedGpuId ? { gpu_mapping_id: selectedGpuId } : {}),
        ...(selectedGpuId && form.gpu_mdev_profile
          ? { gpu_mdev_profile: form.gpu_mdev_profile }
          : {}),
        ...(mode === "scheduled"
          ? (openEnded
            ? { start_at: form.start_at }
            : { start_at: form.start_at, end_at: form.end_at })
          : (!form.immediate_no_end && form.end_at ? { end_at: form.end_at } : {})),
      };

      const created = await VmRequestsService.create(body);
      reportRequestSubmission?.({ id: created.id });
      /* 老師與管理員的立即模式送出後當場核准並開始建置，沒有審核步驟 */
      const autoApproved = mode === "immediate"
        && (!created?.status || created.status === "approved");
      toast.success(t(autoApproved
        ? "RequestFormPage.submitSuccessImmediate"
        : "RequestFormPage.submitSuccess"));
      closeForm();
    } catch (err) {
      toast.error(err?.message ?? t("RequestFormPage.submitFailed"));
    } finally {
      setSubmitting(false);
    }
  }

  /* ── VM 範本選擇：以範本自身規格帶入預設值（磁碟為克隆下限，不可低於範本） ── */
  function handleSelectVmTemplate(v) {
    set("template_id", v);
    if (errors.template_id) setErrors((prev) => ({ ...prev, template_id: "" }));
    const tpl = vmChoices.find((t) => String(t.vmid) === String(v));
    if (!tpl) return;
    if (tpl.cores)     set("cores", Math.min(8, Math.max(1, tpl.cores)));
    if (tpl.memory_mb) set("memory", Math.min(32768, Math.max(512, tpl.memory_mb)));
    // 不以 500 截斷：範本大於上限時，克隆機天生就是範本大小
    if (tpl.disk_gb)   set("disk_size", tpl.disk_gb);
  }

  /* ── 範本選擇（範本系統 2.0）── */
  function handleSelectSysTemplate(id) {
    setSelectedTplId(id);
    if (errors.ostemplate) setErrors((prev) => ({ ...prev, ostemplate: "" }));
    const tpl = lxcSysTemplates.find((t) => t.id === id);
    if (!tpl) return;
    if (tpl.default_cores)  set("cores", Math.min(8, Math.max(1, tpl.default_cores)));
    if (tpl.default_memory) set("memory", Math.min(32768, Math.max(512, tpl.default_memory)));
    if (tpl.default_disk)   set("rootfs_size", Math.max(8, tpl.default_disk));
    if (!form.hostname.trim()) set("hostname", normalizeHostname(tpl.name));
  }

  /* ── 自動模式：統一作業系統選擇 → 直接決定型別與對應欄位 ── */
  function handleAutoOsSelect(value) {
    setAutoOsChoice(value);
    if (errors.template_id || errors.ostemplate) {
      setErrors((prev) => ({ ...prev, template_id: "", ostemplate: "" }));
    }
    if (!value) return;
    const [kind, ...rest] = value.split(":");
    const id = rest.join(":"); // volid 本身含冒號（storage:vztmpl/...）
    if (kind === "vm") {
      setResourceType("vm");
      setSelectedTplId("");
      set("ostemplate", "");
      handleSelectVmTemplate(id);
    } else if (kind === "tpl") {
      setResourceType("lxc");
      set("template_id", "");
      set("ostemplate", "");
      handleSelectSysTemplate(id);
    } else if (kind === "img") {
      setResourceType("lxc");
      setSelectedTplId("");
      set("template_id", "");
      set("ostemplate", id);
    }
  }

  const animCls = closing ? styles.animSlideOutRight : (className ?? "");

  return (
    <div className={`${styles.formPage} ${animCls}`}>
      {/* ── 頁首 ── */}
      <PageHeader title={t("RequestFormPage.title")}>
        <button type="button" className={styles.backBtn} onClick={handleBack} data-guide="request-form-back">
          <MIcon name="arrow_back" size={18} />
          {t("RequestFormPage.back")}
        </button>
      </PageHeader>

      {/* ── 主體：表單 + 右側摘要 ── */}
      <div className={styles.formPageBody}>
        <div className={styles.formScroll}>
          {/* AI 代填一定要說出來：使用者要知道哪些值不是自己填的 */}
          {aiPrefilled && (
            <p className={styles.adviceBox}>
              <MIcon name="edit_note" size={15} />
              {" "}{t("RequestFormPage.aiPrefillNotice")}
            </p>
          )}
          <form id="request-form" onSubmit={handleSubmit} className={styles.form}>
            {/* ── 申請模式（管理員／老師） ── */}
            {isPrivileged && (
              <div className={styles.formSection}>
                <h2 className={styles.sectionTitle}>{t("RequestFormPage.requestModeTitle")}</h2>
                {/* 預約／立即二選一：互斥切換一律用共用 SegmentedControl */}
                <SegmentedControl
                  className={styles.modeSwitch}
                  ariaLabel={t("RequestFormPage.requestModeTitle")}
                  value={mode}
                  onChange={setMode}
                  options={[
                    { value: "scheduled", label: t("RequestFormPage.modeScheduled"), icon: "calendar_month" },
                    { value: "immediate", label: t("RequestFormPage.modeImmediate"), icon: "bolt" },
                  ]}
                />
              </div>
            )}

            {/* ── 資源設定（型別由作業系統選擇 + 規則引擎自動決定，學生免選 QEMU/LXC） ── */}
            <div className={styles.formSection} data-guide="request-resource-settings">
              <h2 className={styles.sectionTitle}>{t("RequestFormPage.resourceSettingsTitle")}</h2>
              <FieldGroup label={t("RequestFormPage.resourceNameLabel")} required error={errors.hostname} name="hostname">
                <input
                  className={styles.input}
                  placeholder="project-alpha-web"
                  value={form.hostname}
                  onChange={(e) => set("hostname", e.target.value)}
                  onBlur={(e) => set("hostname", normalizeHostname(e.target.value))}
                />
              </FieldGroup>

              <FieldGroup label={t("RequestFormPage.osLabel")} required name="ostemplate template_id"
                error={errors.template_id || errors.ostemplate}
                hint={osChosen
                  ? t("RequestFormPage.osHintChosen", { type: resourceType === "vm" ? t("RequestFormPage.typeVm") : t("RequestFormPage.typeLxcContainer") })
                  : t("RequestFormPage.osHintNotChosen")}>
                <SelectField
                  value={autoOsChoice}
                  onChange={handleAutoOsSelect}
                  loading={vmLoading || lxcLoading || sysTplLoading}
                  placeholder={(vmLoading || lxcLoading || sysTplLoading) ? t("RequestFormPage.loading") : t("RequestFormPage.selectOs")}
                >
                  {catalogChoices.length > 0 && (
                    <optgroup label={t("RequestFormPage.optgroupCatalog")}>
                      {catalogChoices.map((tpl) => (
                        <option key={`cat-${tpl.id}`} value={tpl.choice}>
                          {withGpuTag(stripGpuMarker(tpl.name), osNameNeedsGpu(tpl.name) || Boolean(tpl.requires_gpu))}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {vmTemplates.length > 0 && (
                    <optgroup label={isPrivileged ? t("RequestFormPage.optgroupVmTemplate") : t("RequestFormPage.optgroupVmImage")}>
                      {vmTemplates.map((tpl) => (
                        <option key={`vm-${tpl.vmid}`} value={`vm:${tpl.vmid}`}>
                          {withGpuTag(stripGpuMarker(tpl.name), osNameNeedsGpu(tpl.name))}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {isPrivileged && lxcSysTemplates.length > 0 && (
                    <optgroup label={t("RequestFormPage.optgroupContainerTemplate")}>
                      {lxcSysTemplates.map((tpl) => (
                        <option key={`tpl-${tpl.id}`} value={`tpl:${tpl.id}`}>
                          {withGpuTag(t("RequestFormPage.templateVersionLabel", { name: stripGpuMarker(tpl.name), version: tpl.version }), osNameNeedsGpu(tpl.name))}
                        </option>
                      ))}
                    </optgroup>
                  )}
                  {lxcTemplates.length > 0 && (
                    <optgroup label={t("RequestFormPage.optgroupContainerImage")}>
                      {lxcTemplates.map((tpl) => {
                        const img = parseLxcImage(tpl.volid);
                        return (
                          <option key={`img-${tpl.volid}`} value={`img:${tpl.volid}`}>
                            {withGpuTag(img.label, img.needsGpu)}
                          </option>
                        );
                      })}
                    </optgroup>
                  )}
                </SelectField>
                {osSourceFailed && (
                  <p className={styles.fieldError} role="alert">
                    {t("Error.generic", { ns: "common" })}
                    {" "}
                    <button type="button" className={styles.linkBtn} onClick={retryOsSources}>
                      {t("RequestFormPage.retry")}
                    </button>
                  </p>
                )}
                {selectedCatalogItem && (
                  <p className={styles.fieldHint}>
                    {selectedCatalogItem.description
                      || t("RequestFormPage.catalogDefaultDesc")}
                    {" "}{t("RequestFormPage.templateRecommendedSpec", {
                      cores: selectedCatalogItem.cores ?? "—",
                      memory: selectedCatalogItem.memory_mb
                        ? `${(selectedCatalogItem.memory_mb / 1024).toFixed(1)} GB RAM`
                        : t("RequestFormPage.ramDash"),
                    })}
                    {selectedCatalogItem.disk_gb ? ` · ${selectedCatalogItem.disk_gb} GB` : ""}
                  </p>
                )}
              </FieldGroup>

              {/* 帳密欄位：選定作業系統（型別確定）後才顯示 */}
              {osChosen && resourceType === "vm" && (
                <div className={styles.formGrid}>
                  {!isWindowsVm && (
                    <FieldGroup
                      label={t("RequestFormPage.usernameLabel")}
                      required
                      error={errors.username}
                      invalid={usernameHasPolicyError}
                      name="username"
                    >
                      <input
                        className={styles.input}
                        placeholder="student"
                        value={form.username}
                        autoComplete="off"
                        spellCheck={false}
                        aria-invalid={usernameHasPolicyError || undefined}
                        onChange={(e) => set("username", e.target.value)}
                      />
                      {usernameViolations.length > 0 && (
                        <ul className={styles.policyViolations} aria-live="polite">
                          {usernameViolations.map((v) => (
                            <li
                              key={v.code}
                              className={v.severity === "error" ? styles.fieldError : styles.fieldWarning}
                            >
                              <MIcon name={v.severity === "error" ? "error" : "warning"} size={14} />
                              <span>{usernameViolationText(v)}</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </FieldGroup>
                  )}
                  {keepsTemplatePassword ? (
                    <FieldGroup label={t("RequestFormPage.passwordLabel")} name="password">
                      <p className={styles.fieldHint}>{t("RequestFormPage.templatePasswordKept")}</p>
                    </FieldGroup>
                  ) : (
                  <FieldGroup
                    label={t("RequestFormPage.passwordLabel")}
                    required
                    error={errors.password}
                    name="password"
                    hint={isWindowsVm ? t("RequestFormPage.windowsPasswordHint") : undefined}
                  >
                    <PasswordInput
                      className={styles.input}
                      placeholder={t("RequestFormPage.passwordPlaceholder")}
                      value={form.password}
                      onChange={(e) => set("password", e.target.value)}
                    />
                    {isWindowsVm && (
                      <PasswordRules
                        password={form.password}
                        rules={WINDOWS_PASSWORD_RULES}
                        invalid={Boolean(errors.password)}
                      />
                    )}
                  </FieldGroup>
                  )}
                </div>
              )}
              {osChosen && resourceType === "lxc" && keepsTemplatePassword && (
                <FieldGroup label={t("RequestFormPage.passwordLabel")} name="password">
                  <p className={styles.fieldHint}>{t("RequestFormPage.templatePasswordKept")}</p>
                </FieldGroup>
              )}
              {osChosen && resourceType === "lxc" && !keepsTemplatePassword && (
                <FieldGroup label={t("RequestFormPage.passwordLabel")} required error={errors.password} name="password"
                  hint={selectedTpl
                    ? t("RequestFormPage.clonedPasswordHint")
                    : t("RequestFormPage.lxcPasswordHint")}>
                  <PasswordInput
                    className={styles.input}
                    placeholder={t("RequestFormPage.passwordPlaceholder")}
                    value={form.password}
                    onChange={(e) => set("password", e.target.value)}
                  />
                </FieldGroup>
              )}
            </div>

            {/* ── 硬體資源配置 ── */}
            <div className={styles.formSection} data-guide="request-hardware">
              <h2 className={styles.sectionTitle}>{t("RequestFormPage.hardwareConfigTitle")}</h2>

              {selectedCatalogItem && (
                <p className={styles.fieldHint}>
                  {t("RequestFormPage.hardwareConfigHint")}
                </p>
              )}

              {instancesShort && (
                <p className={styles.fieldError} data-field="instances">
                  {t("RequestFormPage.quotaShortInstances")}
                </p>
              )}

              <FieldGroup label={t("RequestFormPage.cpuCoresLabel")} name="cores"
                labelRight={
                  <div className={styles.numberField}>
                    <NumberInput
                      min={coresRange.min} max={coresRange.max} step={1}
                      className={`${styles.input} ${styles.inputNumber}`}
                      value={form.cores}
                      disabled={coresRange.max <= coresRange.min}
                      aria-label={t("RequestFormPage.cpuCoresLabel")}
                      onCommit={(n) => set("cores", n)}
                    />
                    <span className={styles.numberUnit}>{t("RequestFormPage.coresUnit")}</span>
                  </div>
                }
                hint={coresRange.quotaCapped && !coresRange.short
                  ? t("RequestFormPage.quotaCapCores", { max: coresRange.max })
                  : undefined}
                error={quotaShortMessage("cores")}>
                <input
                  type="range" min={coresRange.min} max={coresRange.max} step={1}
                  className={styles.slider}
                  value={form.cores}
                  disabled={coresRange.max <= coresRange.min}
                  onChange={(e) => set("cores", Number(e.target.value))}
                />
                <div className={styles.sliderTicks}>
                  {sliderTicks([1, 2, 4, 6, 8], coresRange).map((tick) => (
                    <span key={tick.value} style={{ left: `${tick.left}%` }}>{tick.label}</span>
                  ))}
                </div>
              </FieldGroup>

              <FieldGroup label={t("RequestFormPage.memoryLabel")} name="memory"
                labelRight={
                  <div className={styles.numberField}>
                    {/* 數字框以 GB 輸入，0.5 GB 一格，定稿時換回 MB */}
                    <NumberInput
                      min={memoryRange.min / 1024} max={memoryRange.max / 1024} step={0.5}
                      className={`${styles.input} ${styles.inputNumber}`}
                      value={form.memory / 1024}
                      disabled={memoryRange.max <= memoryRange.min}
                      aria-label={t("RequestFormPage.memoryLabel")}
                      onCommit={(gb) => set("memory", Math.round(gb * 1024))}
                    />
                    <span className={styles.numberUnit}>GB</span>
                  </div>
                }
                hint={memoryRange.quotaCapped && !memoryRange.short
                  ? t("RequestFormPage.quotaCapMemory", { max: (memoryRange.max / 1024).toFixed(1) })
                  : undefined}
                error={quotaShortMessage("memory")}>
                <input
                  type="range" min={memoryRange.min} max={memoryRange.max} step={512}
                  className={styles.slider}
                  value={form.memory}
                  disabled={memoryRange.max <= memoryRange.min}
                  onChange={(e) => set("memory", Number(e.target.value))}
                />
                <div className={styles.sliderTicks}>
                  {sliderTicks([1024, 8192, 16384, 24576, 32768], memoryRange, formatMemoryTick).map((tick) => (
                    <span key={tick.value} style={{ left: `${tick.left}%` }}>{tick.label}</span>
                  ))}
                </div>
              </FieldGroup>

              <FieldGroup label={t("RequestFormPage.diskSpaceLabel")} name="disk"
                hint={diskRange.quotaCapped && !diskRange.short
                  ? t("RequestFormPage.quotaCapDisk", { max: diskRange.max })
                  : undefined}
                error={quotaShortMessage("disk")}
                labelRight={
                  <div className={styles.numberField}>
                    <NumberInput
                      min={diskRange.min} max={diskRange.max} step={1}
                      className={`${styles.input} ${styles.inputNumber}`}
                      value={form[diskKey]}
                      disabled={diskRange.max <= diskRange.min}
                      aria-label={t("RequestFormPage.diskSpaceLabel")}
                      onCommit={(n) => set(diskKey, n)}
                    />
                    <span className={styles.numberUnit}>GB</span>
                  </div>
                }>
                <input
                  type="range" min={diskRange.min} max={diskRange.max} step={1}
                  className={styles.slider}
                  value={form[diskKey]}
                  disabled={diskRange.max <= diskRange.min}
                  onChange={(e) => set(diskKey, Number(e.target.value))}
                />
              </FieldGroup>
            </div>

            {/* ── GPU（作業系統標記 -GPU、或範本政策要求 GPU 時才顯示）── */}
            {resourceType === "vm" && gpuNeeded && (
              <div className={styles.formSection}>
                <h2 className={styles.sectionTitle}>{t("RequestFormPage.gpuAccelTitle")}</h2>
                {selectedTemplateRequiresGpu && (
                  <p className={styles.fieldHint}>{t("RequestFormPage.templateRequiresGpuHint")}</p>
                )}

                {gpuLoading && (
                  <p className={`${styles.fieldHint} ${styles.fieldHintLoading}`} role="status">
                    <MIcon name="autorenew" size={14} spin />
                    {t("RequestFormPage.gpuRecalculatingHint")}
                  </p>
                )}
                {!gpuLoading && usableGpuOptions.length === 0 && (
                  <p className={styles.fieldHint}>{t("RequestFormPage.noGpuAvailableHint")}</p>
                )}

                <FieldGroup
                  label={t("RequestFormPage.selectGpuLabel")}
                  required
                  error={errors.gpu_mapping_id}
                  name="gpu_mapping_id"
                  hint={t("RequestFormPage.gpuAvailabilityHint")}
                >
                  <SelectField
                    value={form.gpu_mapping_id || "__none__"}
                    onChange={(v) => {
                      setForm((prev) => ({
                        ...prev,
                        ...NO_GPU,
                        gpu_mapping_id: v === "__none__" ? "" : v,
                      }));
                      if (errors.gpu_mapping_id) setErrors((prev) => ({ ...prev, gpu_mapping_id: "" }));
                    }}
                    disabled={gpuLoading || usableGpuOptions.length === 0}
                  >
                    <option value="__none__">{t("RequestFormPage.selectGpuPlaceholder")}</option>
                    {gpuOptions.map((gpu) => (
                      <option key={gpu.mapping_id} value={gpu.mapping_id} disabled={!gpuUsable(gpu)}>
                        {gpuLabel(gpu)}
                      </option>
                    ))}
                  </SelectField>
                </FieldGroup>

                {selectedGpuProfiles.length > 0 && (
                  <FieldGroup
                    label={t("RequestFormPage.vgpuSpecLabel")}
                    hint={t("RequestFormPage.vgpuSpecHint")}
                  >
                    <SelectField
                      value={form.gpu_mdev_profile}
                      onChange={(v) => setForm((prev) => ({ ...prev, gpu_mdev_profile: v, gpu_profile_picked: true }))}
                      placeholder={form.gpu_mdev_profile
                        ? undefined
                        : smallestCreatableProfile
                          ? t("GpuPicker.profilePlaceholder", { ns: "common" })
                          : t("RequestFormPage.noCreatableProfile")}
                    >
                      {selectedGpuProfiles.map((p) => (
                        <option key={p.mdev_type} value={p.mdev_type} disabled={!p.creatable}>
                          {gpuProfileLabel(p)}
                          {p.creatable ? "" : t("RequestFormPage.insufficientMemorySuffix")}
                        </option>
                      ))}
                    </SelectField>
                  </FieldGroup>
                )}
              </div>
            )}

            {/* ── 租借時段 ── */}
            <div className={styles.formSection} data-guide="request-schedule">
              <div className={styles.sectionTitleRow}>
                <h2 className={styles.sectionTitle}>
                  {mode === "immediate" ? t("RequestFormPage.immediateModeSettingsTitle") : t("RequestFormPage.scheduleTitle")}
                </h2>
              </div>

              {mode === "immediate" ? (
                <>
                  <p className={styles.fieldHint}>
                    {t("RequestFormPage.immediateModeHint")}
                  </p>
                  <label className={styles.checkboxLabel}>
                    <input
                      type="checkbox"
                      className={styles.checkbox}
                      checked={form.immediate_no_end}
                      onChange={(e) => set("immediate_no_end", e.target.checked)}
                    />
                    {t("RequestFormPage.noEndDate")}
                  </label>
                  {!form.immediate_no_end && (
                    <FieldGroup label={t("RequestFormPage.endTimeLabel")} required error={errors.end_at} name="end_at">
                      <input
                      type="datetime-local"
                      className={styles.input}
                      min={scheduleBounds.min}
                      max={scheduleBounds.max}
                      value={toDateTimeLocalValue(form.end_at)}
                      onChange={(e) => set("end_at", fromDateTimeLocalValue(e.target.value))}
                      />
                    </FieldGroup>
                  )}
                </>
              ) : (
                <>
                  <div className={styles.scheduleInputGrid}>
                    <FieldGroup label={t("RequestFormPage.startDateLabel")} required error={errors.start_at} name="start_at">
                      <input
                        type="datetime-local"
                        className={styles.input}
                        min={scheduleBounds.min}
                        max={scheduleBounds.max}
                        value={toDateTimeLocalValue(form.start_at)}
                        onChange={(e) => set("start_at", fromDateTimeLocalValue(e.target.value))}
                      />
                    </FieldGroup>
                    {!openEnded && (
                      <FieldGroup label={t("RequestFormPage.endDateLabel")} required error={errors.end_at} name="end_at">
                        <input
                          type="datetime-local"
                          className={styles.input}
                          min={toDateTimeLocalValue(form.start_at) || scheduleBounds.min}
                          max={scheduleBounds.max}
                          value={toDateTimeLocalValue(form.end_at)}
                          onChange={(e) => set("end_at", fromDateTimeLocalValue(e.target.value))}
                        />
                      </FieldGroup>
                    )}
                  </div>
                  {isPrivileged && (
                    <>
                      <label className={styles.checkboxLabel}>
                        <input
                          type="checkbox"
                          className={styles.checkbox}
                          checked={form.scheduled_no_end}
                          onChange={(e) => {
                            set("scheduled_no_end", e.target.checked);
                            setErrors((prev) => ({ ...prev, end_at: "" }));
                          }}
                        />
                        {t("RequestFormPage.noEndDate")}
                      </label>
                      {openEnded && (
                        <p className={styles.fieldHint}>{t("RequestFormPage.scheduledNoEndHint")}</p>
                      )}
                    </>
                  )}
                  {/* 行事曆選的是「起～迄」一段時間；無期限的申請沒有迄日可選，不顯示 */}
                  {!openEnded && (
                  <>
                  <div className={styles.scheduleDivider}><span>{t("RequestFormPage.orUseAvailabilityCalendar")}</span></div>
                  <AvailabilityPanel
                    startAt={form.start_at}
                    endAt={form.end_at}
                    draft={availabilityDraft}
                    onChange={({ start_at, end_at }) => {
                      setForm((prev) => ({ ...prev, start_at: start_at ?? "", end_at: end_at ?? "" }));
                      setErrors((prev) => ({ ...prev, start_at: "", end_at: "" }));
                    }}
                    onDataChange={handleAvailabilityData}
                  />
                  </>
                  )}
                </>
              )}
            </div>

            {/* ── 申請原因 ── */}
            <div className={styles.formSection} data-guide="request-reason">
              <h2 className={styles.sectionTitle}>{t("RequestFormPage.reasonTitle")}<span className={styles.required}> *</span></h2>
              <FieldGroup error={errors.reason} name="reason">
                <textarea
                  className={styles.textarea}
                  placeholder={t("RequestFormPage.reasonPlaceholder")}
                  value={form.reason}
                  onChange={(e) => set("reason", e.target.value)}
                />
                <div className={styles.charCount}>{t("RequestFormPage.charCount", { count: form.reason.length })}</div>
              </FieldGroup>
            </div>

          </form>

          <div className={styles.formActions} data-guide="request-submit">
            <button type="button" className={styles.btnSecondary} onClick={handleBack}>
              {t("RequestFormPage.cancel")}
            </button>
            <button
              type="submit"
              form="request-form"
              className={styles.btnPrimary}
              disabled={submitting}
            >
              {submitting
                ? <><MIcon name="hourglass_empty" size={16} spin />{t("RequestFormPage.submitting")}</>
                : <><MIcon name="send" size={16} />{t("RequestFormPage.submitRequest")}</>
              }
            </button>
          </div>
        </div>

        {/* Desktop 右側面板（申請摘要）*/}
        <div className={styles.rightPanel} data-guide="request-summary">
          <div className={styles.summaryBody}>
              {/* Type / mode chips */}
              <div className={styles.summaryChips}>
                <span className={`${styles.summaryChip} ${resourceType === "lxc" ? styles.summaryChipLxc : styles.summaryChipVm}`}>
                  <MIcon name={resourceType === "lxc" ? "dashboard" : "computer"} size={12} />
                  {resourceType === "lxc" ? t("RequestFormPage.typeLxcContainer") : t("RequestFormPage.typeVm")}
                </span>
                {isPrivileged && (
                  <span className={`${styles.summaryChip} ${mode === "scheduled" ? styles.summaryChipScheduled : styles.summaryChipImmediate}`}>
                    <MIcon name={mode === "scheduled" ? "calendar_month" : "bolt"} size={12} />
                    {mode === "scheduled" ? t("RequestFormPage.modeScheduledShort") : t("RequestFormPage.modeImmediateShort")}
                  </span>
                )}
              </div>

              <div className={styles.summaryDivider} />

              <div className={styles.summaryRow}>
                <span className={styles.summaryLabel}>{t("RequestFormPage.summaryName")}</span>
                <span className={`${styles.summaryValue} ${!form.hostname ? styles.summaryValueMuted : ""}`}>
                  {form.hostname || t("RequestFormPage.notFilled")}
                </span>
              </div>

              {resourceType === "lxc" && (
                selectedTpl ? (
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>{t("RequestFormPage.summaryTemplate")}</span>
                    <span className={styles.summaryValue}>{selectedTpl.name}</span>
                  </div>
                ) : (
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>{t("RequestFormPage.summaryImage")}</span>
                    <span className={`${styles.summaryValue} ${!form.ostemplate ? styles.summaryValueMuted : ""}`}>
                      {form.ostemplate ? formatOstemplate(form.ostemplate) : t("RequestFormPage.notSelected")}
                    </span>
                  </div>
                )
              )}

              {resourceType === "vm" && (
                <>
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>{t("RequestFormPage.summaryOs")}</span>
                    <span className={`${styles.summaryValue} ${!form.template_id ? styles.summaryValueMuted : ""}`}>
                      {form.template_id
                        ? (vmChoices.find((tpl) => String(tpl.vmid) === String(form.template_id))?.name ?? form.template_id)
                        : t("RequestFormPage.notSelected")}
                    </span>
                  </div>
                  {(isWindowsVm || form.username) && (
                    <div className={styles.summaryRow}>
                      <span className={styles.summaryLabel}>{t("RequestFormPage.summaryUsername")}</span>
                      <span className={styles.summaryValue}>
                        {isWindowsVm ? t("RequestFormPage.windowsFixedAdmin") : form.username}
                      </span>
                    </div>
                  )}
                </>
              )}

              <div className={styles.summaryDivider} />

              <div className={styles.summaryRow}>
                <span className={styles.summaryLabel}>CPU</span>
                <span className={styles.summaryValue}>{t("RequestFormPage.coresValue", { count: form.cores })}</span>
              </div>
              <div className={styles.summaryRow}>
                <span className={styles.summaryLabel}>{t("RequestFormPage.summaryMemory")}</span>
                <span className={styles.summaryValue}>{(form.memory / 1024).toFixed(1)} GB</span>
              </div>
              <div className={styles.summaryRow}>
                <span className={styles.summaryLabel}>{t("RequestFormPage.summaryDisk")}</span>
                <span className={styles.summaryValue}>
                  {resourceType === "lxc" ? form.rootfs_size : form.disk_size} GB
                </span>
              </div>
              {resourceType === "vm" && form.gpu_mapping_id && (
                <div className={styles.summaryRow}>
                  <span className={styles.summaryLabel}>GPU</span>
                  <span className={styles.summaryValue}>
                    {selectedGpu?.description || form.gpu_mapping_id}
                  </span>
                </div>
              )}
              {resourceType === "vm" && form.gpu_mapping_id && form.gpu_mdev_profile && (
                <div className={styles.summaryRow}>
                  <span className={styles.summaryLabel}>{t("RequestFormPage.vgpuSpecLabel")}</span>
                  <span className={styles.summaryValue}>
                    {selectedProfile ? gpuProfileLabel(selectedProfile) : form.gpu_mdev_profile}
                  </span>
                </div>
              )}

              <div className={styles.summaryDivider} />

              {mode === "immediate" ? (
                <div className={styles.summaryRow}>
                  <span className={styles.summaryLabel}>{t("RequestFormPage.summaryPeriod")}</span>
                  <span className={styles.summaryValue}>
                    {form.immediate_no_end
                      ? t("RequestFormPage.immediateUnlimited")
                      : form.end_at ? t("RequestFormPage.untilDate", { date: formatShortDateTime(form.end_at) }) : t("RequestFormPage.startsImmediately")}
                  </span>
                </div>
              ) : form.start_at && (openEnded || form.end_at) ? (
                <>
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>{t("RequestFormPage.summaryStart")}</span>
                    <span className={styles.summaryTimeValue}>{formatShortDateTime(form.start_at)}</span>
                  </div>
                  <div className={styles.summaryRow}>
                    <span className={styles.summaryLabel}>{t("RequestFormPage.summaryEnd")}</span>
                    <span className={styles.summaryTimeValue}>
                      {openEnded ? t("RequestFormPage.summaryNoEnd") : formatShortDateTime(form.end_at)}
                    </span>
                  </div>
                </>
              ) : (
                <div className={styles.summaryRow}>
                  <span className={styles.summaryLabel}>{t("RequestFormPage.summaryPeriod")}</span>
                  <span className={`${styles.summaryValue} ${styles.summaryValueMuted}`}>{t("RequestFormPage.notSelected")}</span>
                </div>
              )}
          </div>
        </div>
      </div>


    </div>
  );
}
