/**
 * 首頁機器卡的終端輸出：把機器的零散資訊（VMID、系統、上次使用、運行時間、IP、
 * 用量、到期、自動關機）排成幾行「終端輸出」。這裡只做「資料 → 行」，
 * 外觀交給 MachineTerminal；沒有的欄位就不印那一行，不補假資料。
 * 終端的欄位名（last、uptime…）刻意維持英文當終端語彙，需要文字的值才走 i18n。
 */
/* 自動關機原因文案與純日期拆解跟資源詳情頁（OverviewTab、LifecycleCard）共用 */
import {
  AUTO_STOP_REASON_KEYS,
  effectiveExpiryIso,
  isExpiryFromWindow,
  parseDateOnly,
} from "../resources/detail/lifecycleFormat";
import { formatExpiryDate } from "../../../utils/formatDate";

export const TERMINAL_ROWS = 7;
/* 用量過這條線，格子與數字轉成警示色 */
export const USAGE_HIGH = 0.85;

const KEY_WIDTH = 8;
const GB = 1024 ** 3;
const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

/* 開機沒有真實進度可讀，逐行印出這段開機訊息當作「正在開」的回饋 */
const BOOT_LINES = {
  vm: [
    ["dim", "SeaBIOS (version 1.16.3)"],
    ["dim", "Booting from Hard Disk..."],
    ["ok", "Mounted /boot/efi."],
    ["ok", "Reached target Network."],
    ["ok", "Started ssh.service."],
    ["ok", "Reached target Login Prompts."],
  ],
  lxc: [
    ["dim", "lxc-start: starting container"],
    ["ok", "Started Journal Service."],
    ["ok", "Reached target Network."],
    ["ok", "Started ssh.service."],
    ["ok", "Reached target Login Prompts."],
  ],
};

export const padKey = (key) => key.padEnd(KEY_WIDTH);
const clamp01 = (value) => Math.min(1, Math.max(0, Number(value) || 0));
const pad2 = (n) => String(n).padStart(2, "0");
const shortDate = (date) => `${date.getMonth() + 1}/${date.getDate()}`;
const clock = (date) => `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;

/** 距離 expiry_date（純日期，依本地時區拆解）還有幾天；今天到期回 0、已過期為負數 */
export function daysUntil(dateStr, now = Date.now()) {
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  return Math.round((parseDateOnly(dateStr).getTime() - today.getTime()) / DAY);
}

/** 「3 小時前」「昨天」：交給 Intl 依介面語系產生，不另開翻譯字串 */
export function formatRelative(timestamp, now, lang) {
  const rtf = new Intl.RelativeTimeFormat(lang, { numeric: "auto" });
  const ago = now - timestamp;
  if (ago < MINUTE) return rtf.format(0, "second");
  if (ago < HOUR) return rtf.format(-Math.floor(ago / MINUTE), "minute");
  if (ago < DAY) return rtf.format(-Math.floor(ago / HOUR), "hour");
  /* numeric: "auto" 的「昨天」「前天」是日曆日用語，所以滿一天之後改數本地日曆日
     相差幾天，而不是經過的毫秒數除以 24 小時：46 小時前若跨兩個日曆日是「前天」 */
  const then = new Date(timestamp);
  const current = new Date(now);
  then.setHours(0, 0, 0, 0);
  current.setHours(0, 0, 0, 0);
  return rtf.format(-Math.round((current.getTime() - then.getTime()) / DAY), "day");
}

/** 終端語彙的運行時間：2 h 14 min、3 d 4 h */
export function formatUptime(seconds) {
  if (seconds == null || seconds < 0) return null;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return "<1 min";
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  return hours < 24 ? `${hours} h ${minutes % 60} min` : `${Math.floor(hours / 24)} d ${hours % 24} h`;
}

function gib(bytes) {
  const value = bytes / GB;
  return value >= 10 || Number.isInteger(value) ? String(Math.round(value)) : value.toFixed(1);
}

function header(machine) {
  const type = machine.type === "lxc" ? "lxc" : "vm";
  const os = machine.guest_os?.pretty_name ?? machine.os_info ?? "";
  return { kind: "comment", text: `# ${type} ${machine.vmid ?? "—"}${os ? `  ${os}` : ""}` };
}

/* 只在七天內（或已過期）才值得佔一行；到期日取 expiry_date 與核准時段迄較早者，
   自己申請的機器通常沒有 expiry_date，讓它過期的是 window_end_at */
function expiryRow(machine, now, t) {
  const effective = effectiveExpiryIso(machine);
  if (!effective) return null;
  const days = daysUntil(effective, now);
  if (days > 7) return null;
  /* 實際界線不是當天 23:59：純日期是到期日 00:00 UTC（formatExpiryDate 依本地時區
     標出，例如台北 08:00）；來自核准時段時用 window_end_at 自己的時刻，不套 00:00 UTC */
  let cutoffAt = null;
  let cutoffLabel = null;
  if (isExpiryFromWindow(machine) && machine.window_end_at) {
    const end = new Date(machine.window_end_at);
    if (!Number.isNaN(end.getTime())) {
      cutoffAt = end;
      cutoffLabel = t("ExpiryDate.cutoff", { ns: "common", time: clock(end) });
    }
  } else if (/^\d{4}-\d{2}-\d{2}$/.test(String(machine.expiry_date ?? ""))) {
    const parsed = parseDateOnly(String(machine.expiry_date).slice(0, 10));
    if (!Number.isNaN(parsed.getTime())) {
      cutoffAt = new Date(Date.UTC(parsed.getFullYear(), parsed.getMonth(), parsed.getDate()));
    }
    cutoffLabel = formatExpiryDate(String(machine.expiry_date))?.cutoff ?? null;
  }
  const passed = cutoffAt != null && now >= cutoffAt.getTime();
  let when;
  if (passed) {
    when = days < 0
      ? t("OverviewTab.expiryExpired", { count: -days })
      : t("OverviewTab.expiryExpiredNow");
  } else if (days === 0) {
    when = cutoffLabel
      ? t("OverviewTab.expiryTodayCutoff", { cutoff: cutoffLabel })
      : t("OverviewTab.expiryToday");
  } else {
    when = t("OverviewTab.expiryDaysLeft", { count: days });
  }
  return {
    kind: "kv",
    key: passed ? "expired" : "expires",
    value: `${shortDate(parseDateOnly(effective))}  ${when}`,
    tone: passed ? "danger" : "warn",
  };
}

/* 已排定的自動關機（閒置、時段結束、練習時數用完…），過去的時間不再提 */
function autoStopRow(machine, now, t) {
  if (!machine.auto_stop_at) return null;
  const at = new Date(machine.auto_stop_at);
  if (Number.isNaN(at.getTime()) || at.getTime() <= now) return null;
  const when = at.toDateString() === new Date(now).toDateString() ? clock(at) : `${shortDate(at)} ${clock(at)}`;
  const reasonKey = AUTO_STOP_REASON_KEYS[machine.auto_stop_reason];
  return { kind: "kv", key: "stop", value: reasonKey ? `${when}  ${t(reasonKey)}` : when, tone: "warn" };
}

/* 個人申請的核准使用時段擋住開機時（後端 start_blocked_reason），印出時段的起訖 */
function windowRow(machine, t) {
  if (machine.start_blocked_reason === "window_ended" && machine.window_end_at) {
    const end = new Date(machine.window_end_at);
    return { kind: "kv", key: "window", value: `${shortDate(end)}  ${t("HomeOverview.windowEnded")}`, tone: "danger" };
  }
  if (machine.start_blocked_reason === "window_not_started" && machine.window_start_at) {
    const start = new Date(machine.window_start_at);
    return { kind: "kv", key: "window", value: `${shortDate(start)} ${clock(start)}  ${t("HomeOverview.windowStarts")}`, tone: "warn" };
  }
  return null;
}

function lastRow(machine, now, lang) {
  if (!machine.usedAt) return null;
  return {
    kind: "kv",
    key: "last",
    value: formatRelative(machine.usedAt, now, lang),
    fresh: now - machine.usedAt < MINUTE,
  };
}

function meter(key, share, label) {
  return { kind: "meter", key, share, label, high: share >= USAGE_HIGH };
}

/**
 * view：running / connecting（執行中且正在開主控台）/ starting / stopped /
 *       provisioning / failed / expired / scheduled / paused / deleting / unknown
 * 回傳 rows（固定行）、boot（開機時逐行印出的訊息）、footer（貼底的一行）。
 * 警示（自動關機、到期）排在最前面，行數超過時先捨棄後面的用量。
 */
export function buildTerminal(machine, { view, now = Date.now(), lang = "zh-TW", t = (key) => key }) {
  const rows = [header(machine)];
  const last = lastRow(machine, now, lang);
  const expiry = expiryRow(machine, now, t);
  let boot = null;
  let footer = null;

  switch (view) {
    case "running":
    case "connecting": {
      rows.push(autoStopRow(machine, now, t), expiry, last);
      const uptime = formatUptime(machine.uptime);
      if (uptime) rows.push({ kind: "kv", key: "uptime", value: uptime });
      if (machine.ip_address) rows.push({ kind: "kv", key: "ip", value: machine.ip_address });
      if (machine.cpu != null) {
        const share = clamp01(machine.cpu);
        rows.push(meter("cpu", share, `${Math.round(share * 100)}%`));
      }
      if (machine.mem != null && machine.maxmem > 0) {
        rows.push(meter("memory", clamp01(machine.mem / machine.maxmem), `${gib(machine.mem)}/${gib(machine.maxmem)}G`));
      }
      if (view === "connecting") footer = { text: "$ console", cursor: true };
      break;
    }
    case "starting":
      boot = BOOT_LINES[machine.type === "lxc" ? "lxc" : "vm"].map(([tone, text]) => (
        tone === "ok" ? { kind: "log", tag: "OK", text } : { kind: "text", text, tone }
      ));
      footer = { text: "login: ", cursor: true };
      break;
    case "stopped": {
      const window = windowRow(machine, t);
      /* 時段已結束時，windowRow 印出的結束日與 expires 會重複；時段還沒開始時印的是
         開始時間，和到期日不重複，七天內的到期提醒仍要印 */
      rows.push(window, machine.start_blocked_reason === "window_ended" ? null : expiry, last);
      footer = { text: "○ powered off", tone: "dim" };
      break;
    }
    case "provisioning":
      rows.push({ kind: "text", text: "cloud-init  building…" });
      footer = { progress: true };
      break;
    case "failed":
      rows.push({ kind: "log", tag: "FAIL", text: "provisioning failed" }, last);
      footer = { text: "○ unavailable", tone: "dim" };
      break;
    case "expired":
      rows.push(expiry ?? { kind: "kv", key: "status", value: "expired", tone: "danger" }, last);
      footer = { text: "○ expired", tone: "dim" };
      break;
    case "scheduled":
      rows.push({ kind: "kv", key: "status", value: "scheduled", tone: "dim" }, last);
      footer = { text: "○ scheduled", tone: "dim" };
      break;
    case "paused":
      rows.push({ kind: "kv", key: "status", value: "paused", tone: "dim" }, last);
      footer = { text: "○ paused", tone: "dim" };
      break;
    case "deleting":
      rows.push({ kind: "kv", key: "status", value: "deleting", tone: "danger" }, last);
      footer = { text: "○ deleting", tone: "dim" };
      break;
    default:
      rows.push({ kind: "kv", key: "status", value: "unknown", tone: "dim" }, last);
  }

  const budget = TERMINAL_ROWS - (footer ? 1 : 0);
  return { rows: rows.filter(Boolean).slice(0, budget), boot, footer };
}
