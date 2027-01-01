import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import {
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import styles from "./AiMonitoringPage.module.scss";
import MIcon from "../../../components/MIcon";
import { formatDateTime, formatTime } from "../../../utils/formatDate";
import { browserTimeZone } from "../../../utils/timeZone";
import i18n from "../../../i18n";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import DataTable from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import useTableFit from "../../../hooks/useTableFit";
import { MonitoringService } from "../../../services/monitoring";
import { AiMonitoringService } from "../../../services/aiMonitoring";
import { downloadBlob } from "../../../services/api";
import {
  useAiMonitoringOverviewQuery,
  useAiMonitoringRuntimeQuery,
  useAiProxyCallsQuery,
  useAiTemplateCallsQuery,
  useAiUsersUsageQuery,
} from "../../../queries/aiMonitoring";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import PageHeader from "../../../components/PageHeader/PageHeader";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import ToolbarSearch from "../../../components/DataToolbar/ToolbarSearch";
import Tabs from "../../../components/Tabs/Tabs";
import {
  formatDuration,
  formatModelDisplay,
  formatTokenRate,
  formatTokens,
  formatTokensAxis,
  isOkStatus,
  presetToBucket,
  presetToRange,
  usageEvidence,
} from "../aiFormat";

const EMPTY = Object.freeze([]);

/* 明細查詢的清單與筆數（count 缺席時用清單長度）。
   view 有錯誤時（這個 key 還沒拿到資料、背景重試中）回空：keepPreviousData 的佔位資料
   是上一個區間的，不能在錯誤畫面旁邊露出舊區間的清單 */
function listRows(listQuery, view) {
  if (view?.error) return EMPTY;
  return listQuery.data?.data ?? EMPTY;
}

function listCount(listQuery, view) {
  if (view?.error) return 0;
  return listQuery.data?.count ?? listQuery.data?.data?.length ?? 0;
}

function modelKey(modelName) {
  return formatModelDisplay(modelName).toLocaleLowerCase();
}

export function mergeModelRows(usageModels = [], runtimeModels = [], usageKnown = true, deploymentHealthAvailable = true) {
  const rows = new Map();

  usageModels.forEach((model) => {
    const key = modelKey(model.model_name);
    /* 後端依原始名稱分組：路徑與 org/name、大小寫不同的名稱會對到同一個顯示 key，
       後面那筆不能蓋掉前面的用量（清單已依呼叫數排序，執行狀態併到第一筆） */
    rows.set(rows.has(key) ? `raw:${model.model_name}` : key, {
      ...model,
      proxy_calls: model.proxy_calls ?? 0,
      template_calls: model.template_calls ?? 0,
      runtime_name: null,
      runtime_status: null,
      healthy_deployments: null,
      unhealthy_deployments: null,
    });
  });

  runtimeModels.forEach((runtimeModel) => {
    const key = modelKey(runtimeModel.name);
    const usage = rows.get(key);
    /* 總覽還沒成功（載入中或失敗）時用量是未知，不是 0：填 null 讓格子顯示「—」；
       總覽成功、清單裡沒有這個模型時才是真的沒被呼叫，填 0 */
    const unknownUsage = usage?.total_calls == null && !usageKnown ? null : 0;
    rows.set(key, {
      model_name: usage?.model_name ?? runtimeModel.name,
      total_calls: usage?.total_calls ?? unknownUsage,
      total_tokens: usage?.total_tokens ?? unknownUsage,
      failed_calls: usage?.failed_calls ?? unknownUsage,
      error_rate: usage?.error_rate ?? null,
      avg_latency_ms: usage?.avg_latency_ms ?? null,
      proxy_calls: usage?.proxy_calls ?? unknownUsage,
      template_calls: usage?.template_calls ?? unknownUsage,
      runtime_name: runtimeModel.name,
      runtime_status: runtimeModel.status ?? "unknown",
      /* /health 探測失敗時部署數是「不知道」，不是 0：填 null 讓格子顯示無法取得 */
      healthy_deployments: deploymentHealthAvailable ? (runtimeModel.healthy_deployments ?? 0) : null,
      unhealthy_deployments: deploymentHealthAvailable ? (runtimeModel.unhealthy_deployments ?? 0) : null,
    });
  });

  return Array.from(rows.values()).sort((a, b) => (b.total_calls ?? 0) - (a.total_calls ?? 0));
}

function formatNumber(n) {
  if (n == null) return "—";
  return new Intl.NumberFormat(i18n.language).format(n);
}

/** 匯出檔名用本地日期（不用 UTC 日期，以免跨日） */
export function exportFileName(now = new Date()) {
  const pad = (value) => String(value).padStart(2, "0");
  return `skylab-ai-usage-${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}.csv`;
}

function formatPercent(value) {
  if (value == null) return "—";
  return `${Number(value).toFixed(Number(value) % 1 === 0 ? 0 : 1)}%`;
}

function formatDelta(value, unit = "%") {
  if (value == null) return null;
  const number = Number(value);
  const sign = number > 0 ? "+" : "";
  return `${sign}${number.toFixed(number % 1 === 0 ? 0 : 1)}${unit}`;
}

function formatChartTime(value, bucket) {
  if (!value) return "—";
  const date = new Date(value);
  return date.toLocaleDateString(
    i18n.language,
    bucket === "hour"
      ? { month: "numeric", day: "numeric", hour: "2-digit" }
      : { month: "numeric", day: "numeric" },
  );
}

function StatusBadge({ status }) {
  const { t } = useTranslation("ai");
  const ok = isOkStatus(status);
  return (
    <span className={`${styles.badge} ${ok ? styles.badge_success : styles.badge_danger}`}>
      <span className={styles.dot} />
      {ok ? t("AiMonitoringPage.statusSuccess") : t("AiMonitoringPage.statusFail")}
    </span>
  );
}

/* 姓名、Email 單行截斷（Email 不從中間折成兩行），全文在 title */
function UserCell({ email, fullName, fallback }) {
  const name = fullName || fallback || "—";
  return (
    <div className={styles.userCell}>
      <div className={styles.userName} title={String(name)}>{name}</div>
      {email ? <div className={styles.userEmail} title={email}>{email}</div> : null}
    </div>
  );
}

/* 收進其他欄的使用者一行：「姓名 · Email」（沒有姓名就只有 Email，兩個都沒有才寫使用者 ID） */
function userLine(item) {
  return [item.user_full_name, item.user_email].filter(Boolean).join(" · ") || String(item.user_id ?? "—");
}

function MetricCard({ icon, tone, label, value, detail, delta, deltaTone }) {
  return (
    <div className={styles.metricCard}>
      <div className={`${styles.metricIcon} ${styles[`metricIcon_${tone}`]}`}>
        <MIcon name={icon} size={19} />
      </div>
      <div className={styles.metricBody}>
        <span className={styles.metricLabel}>{label}</span>
        <span className={styles.metricValue}>{value}</span>
        {/* 沒有比較值（前期沒有資料或總覽還沒到）時 delta 是 null，只顯示說明文字，不套成功／危險色 */}
        <span className={`${styles.metricDetail} ${delta && deltaTone ? styles[`metricDetail_${deltaTone}`] : ""}`}>
          {delta || detail}
        </span>
      </div>
    </div>
  );
}

function TrendTooltip({ active, payload, label, bucket, t }) {
  if (!active || !payload?.length) return null;
  const row = payload[0]?.payload;
  return (
    <div className={styles.tooltip}>
      <div className={styles.tooltipTitle}>{formatChartTime(row?.bucket_start ?? label, bucket)}</div>
      <div className={styles.tooltipRow}>
        <span>{t("AiMonitoringPage.chartCalls")}</span>
        <strong>{formatNumber(row?.total_calls)}</strong>
      </div>
      <div className={styles.tooltipRow}>
        <span>{t("AiMonitoringPage.chartFailed")}</span>
        <strong className={styles.tooltipDanger}>{formatNumber(row?.failed_calls)}</strong>
      </div>
      <div className={styles.tooltipRow}>
        <span>{t("AiMonitoringPage.chartTokens")}</span>
        <strong>{formatTokens(row?.total_tokens)}</strong>
      </div>
      <div className={styles.tooltipRow}>
        <span>{t("AiMonitoringPage.chartErrorRate")}</span>
        <strong>{formatPercent(row?.error_rate)}</strong>
      </div>
      <div className={styles.tooltipRow}>
        <span>{t("AiMonitoringPage.chartLatency")}</span>
        <strong>{formatDuration(row?.avg_latency_ms)}</strong>
      </div>
    </div>
  );
}

const TREND_METRICS = {
  calls: { dataKey: "total_calls", labelKey: "AiMonitoringPage.chartCalls", color: "var(--color-primary)", format: formatNumber, allowDecimals: false },
  /* Y 軸刻度用不帶一位小數的寫法（600K 而非 600.0K），提示框維持 formatTokens */
  tokens: { dataKey: "total_tokens", labelKey: "AiMonitoringPage.chartTokens", color: "var(--color-info)", format: formatTokensAxis, allowDecimals: false },
  failed: { dataKey: "failed_calls", labelKey: "AiMonitoringPage.chartFailed", color: "var(--color-danger)", format: formatNumber, allowDecimals: false },
  error: { dataKey: "error_rate", labelKey: "AiMonitoringPage.chartErrorRate", color: "var(--color-danger)", format: formatPercent, allowDecimals: true },
  latency: { dataKey: "avg_latency_ms", labelKey: "AiMonitoringPage.chartLatency", color: "var(--color-info)", format: formatDuration, allowDecimals: true },
};

/* 後端 series 只含「有呼叫」的 bucket，類別型 X 軸會把空檔壓掉、前後兩點直接連線，
   看起來像連續使用。依第一筆 bucket_start 為錨點補齊整段時間格：沒有紀錄的格子
   total_calls、failed_calls、total_tokens 填 0，error_rate、avg_latency_ms 填 null。
   有 startDate／endDate 時補到包含起訖的格子（首尾的空檔也要看得到），沒有就只補
   最早與最晚一筆之間的空檔。
   day bucket 是後端依瀏覽器時區切的當地午夜，跨夏令時間切換後相鄰兩格相差 23 或 25 小時，
   不能用固定 86,400,000 毫秒步進：改用當地日曆日步進，並以當地日期當 key 對應真實資料。
   hour bucket 維持固定 3,600,000 毫秒。格子沒有對到的真實資料要併入後依時間排序，不可丟掉。 */

function pad2(value) {
  return String(value).padStart(2, "0");
}

function dateKeyOf(parts) {
  return `${parts.year}-${pad2(parts.month)}-${pad2(parts.day)}`;
}

function localDateParts(instantMs, timeZone) {
  if (!timeZone) {
    const date = new Date(instantMs);
    return { year: date.getFullYear(), month: date.getMonth() + 1, day: date.getDate() };
  }
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date(instantMs));
    const lookup = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return { year: Number(lookup.year), month: Number(lookup.month), day: Number(lookup.day) };
  } catch {
    const date = new Date(instantMs);
    return { year: date.getFullYear(), month: date.getMonth() + 1, day: date.getDate() };
  }
}

function shiftDateKey(key, deltaDays) {
  const [year, month, day] = key.split("-").map(Number);
  const shifted = new Date(Date.UTC(year, month - 1, day + deltaDays));
  return `${shifted.getUTCFullYear()}-${pad2(shifted.getUTCMonth() + 1)}-${pad2(shifted.getUTCDate())}`;
}

/* 把「timeZone 的當地午夜」換算成 UTC 毫秒：先猜 UTC 午夜，再依該時區的偏移修正一次 */
function localMidnightMs(key, timeZone) {
  const [year, month, day] = key.split("-").map(Number);
  if (!timeZone) return new Date(year, month - 1, day).getTime();
  try {
    const formatter = new Intl.DateTimeFormat("en-US", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    });
    const offsetAt = (utcMs) => {
      const parts = Object.fromEntries(
        formatter.formatToParts(new Date(utcMs)).map((part) => [part.type, part.value]),
      );
      return Date.UTC(
        Number(parts.year),
        Number(parts.month) - 1,
        Number(parts.day),
        Number(parts.hour) % 24,
        Number(parts.minute),
        Number(parts.second),
      ) - utcMs;
    };
    const guess = Date.UTC(year, month - 1, day);
    const corrected = guess - offsetAt(guess);
    return guess - offsetAt(corrected);
  } catch {
    return new Date(year, month - 1, day).getTime();
  }
}

function zeroTrendRow(bucketStart) {
  return {
    bucket_start: bucketStart,
    total_calls: 0,
    successful_calls: 0,
    failed_calls: 0,
    total_tokens: 0,
    error_rate: null,
    avg_latency_ms: null,
    proxy_calls: 0,
    template_calls: 0,
  };
}

export function fillTrendSeriesGaps(series, bucket, startDate, endDate, timeZone) {
  if (!Array.isArray(series) || series.length === 0) return series ?? [];
  const zone = timeZone ?? browserTimeZone();
  const validRows = [];
  for (const row of series) {
    const time = new Date(row?.bucket_start).getTime();
    if (!Number.isNaN(time)) validRows.push({ row, time });
  }
  if (validRows.length === 0) return series;

  if (bucket === "hour") {
    const stepMs = 3_600_000;
    const byTime = new Map();
    let anchor = Number.POSITIVE_INFINITY;
    let lastTime = Number.NEGATIVE_INFINITY;
    const duplicateRows = [];
    for (const { row, time } of validRows) {
      if (byTime.has(time)) duplicateRows.push(row);
      else byTime.set(time, row);
      anchor = Math.min(anchor, time);
      lastTime = Math.max(lastTime, time);
    }
    const startTime = new Date(startDate).getTime();
    const endTime = new Date(endDate).getTime();
    let firstTime = anchor;
    let lastGridTime = lastTime;
    if (!Number.isNaN(startTime) && !Number.isNaN(endTime) && endTime >= startTime) {
      firstTime = anchor - Math.ceil((anchor - startTime) / stepMs) * stepMs;
      lastGridTime = anchor + Math.floor((endTime - anchor) / stepMs) * stepMs;
    }
    const gridTimes = new Set();
    const filled = [];
    for (let cursor = firstTime; cursor <= lastGridTime; cursor += stepMs) {
      gridTimes.add(cursor);
      filled.push(byTime.get(cursor) ?? zeroTrendRow(new Date(cursor).toISOString()));
    }
    /* 對不到小時格或重複時間戳的真實資料併入，不可丟掉 */
    for (const { row, time } of validRows) {
      if (!gridTimes.has(time)) filled.push(row);
    }
    for (const row of duplicateRows) {
      if (gridTimes.has(new Date(row.bucket_start).getTime())) filled.push(row);
    }
    return filled.sort(
      (a, b) => new Date(a.bucket_start).getTime() - new Date(b.bucket_start).getTime(),
    );
  }

  /* day：以當地日期為 key，依日曆日逐日產生格子 */
  const byDate = new Map();
  const unmatched = [];
  let firstKey = null;
  let lastKey = null;
  for (const { row, time } of validRows) {
    const key = dateKeyOf(localDateParts(time, zone));
    if (!firstKey || key < firstKey) firstKey = key;
    if (!lastKey || key > lastKey) lastKey = key;
    if (byDate.has(key)) unmatched.push(row);
    else byDate.set(key, row);
  }
  const startTime = new Date(startDate).getTime();
  const endTime = new Date(endDate).getTime();
  if (!Number.isNaN(startTime) && !Number.isNaN(endTime) && endTime >= startTime) {
    const startKey = dateKeyOf(localDateParts(startTime, zone));
    const endKey = dateKeyOf(localDateParts(endTime, zone));
    if (startKey < firstKey) firstKey = startKey;
    if (endKey > lastKey) lastKey = endKey;
  }
  const filled = [];
  for (let key = firstKey; ; key = shiftDateKey(key, 1)) {
    filled.push(byDate.get(key) ?? zeroTrendRow(new Date(localMidnightMs(key, zone)).toISOString()));
    if (key === lastKey) break;
  }
  for (const row of unmatched) filled.push(row);
  return filled.sort(
    (a, b) => new Date(a.bucket_start).getTime() - new Date(b.bucket_start).getTime(),
  );
}

function TrendChart({ series, bucket, loading, metric, t, startDate, endDate }) {
  const filledSeries = useMemo(
    () => fillTrendSeriesGaps(series, bucket, startDate, endDate, browserTimeZone()),
    [series, bucket, startDate, endDate],
  );
  if (loading) return <LoadingState text={t("AiMonitoringPage.loadingTrend")} />;
  if (!series?.length) {
    return <EmptyState icon="show_chart" title={t("AiMonitoringPage.emptyTrendTitle")} />;
  }
  const activeMetric = TREND_METRICS[metric] ?? TREND_METRICS.calls;

  return (
    <div className={styles.chartFrame}>
      <ResponsiveContainer width="100%" height={300}>
        <ComposedChart data={filledSeries} margin={{ top: 12, right: 12, left: 0, bottom: 4 }}>
          <CartesianGrid stroke="var(--color-border)" strokeDasharray="3 3" vertical={false} />
          <XAxis
            dataKey="bucket_start"
            tickFormatter={(value) => formatChartTime(value, bucket)}
            tick={{ fill: "var(--color-text-muted)", fontSize: 11 }}
            axisLine={false}
            tickLine={false}
            minTickGap={28}
          />
          <YAxis
            allowDecimals={activeMetric.allowDecimals}
            tickFormatter={activeMetric.format}
            tick={{ fill: "var(--color-text-muted)", fontSize: 11 }}
            axisLine={false}
            tickLine={false}
            /* 刻度文字要往左留得下「600K」「10,000」：margin left 為 0、軸寬 64，
               否則 SVG 左緣會裁掉第一個數字 */
            width={64}
          />
          <Tooltip
            content={<TrendTooltip bucket={bucket} t={t} />}
            cursor={{ fill: "var(--color-hover)", opacity: 0.45 }}
          />
          <Line
            type="monotone"
            dataKey={activeMetric.dataKey}
            name={t(activeMetric.labelKey)}
            stroke={activeMetric.color}
            strokeWidth={2.5}
            dot={false}
            activeDot={{ r: 4, strokeWidth: 0 }}
            connectNulls
          />
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  );
}

function CompactHealthPanel({ items, loading, t, onOpen }) {
  return (
    <section className={`${styles.panel} ${styles.healthPanel}`} aria-labelledby="runtime-heading" data-guide="ai-monitoring-health">
      <div className={styles.panelHeader}>
        <div>
          <h2 id="runtime-heading" className={styles.panelTitle}>
            <MIcon name="health_and_safety" size={18} />
            {t("AiMonitoringPage.healthTitle")}
          </h2>
        </div>
        {!loading && <span className={styles.healthIssueCount} aria-label={t("AiMonitoringPage.healthIssueCount", { count: items.length })}>{items.length}</span>}
      </div>

      {loading ? (
        <LoadingState text={t("AiMonitoringPage.loadingRuntime")} />
      ) : (
        <div className={styles.healthList}>
          {items.map((item) => {
            const tone = item.tone === "critical" ? "danger" : item.tone;
            return (
              <button type="button" key={item.key} className={styles.healthRow} onClick={() => onOpen(item.target)}>
                <span className={`${styles.healthDot} ${styles[`healthDot_${tone}`]}`} />
                <span className={styles.healthCopy}>
                  <strong>{item.title}</strong>
                  <small>{item.detail}</small>
                </span>
                <MIcon name="chevron_right" size={17} />
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}

function ModelRuntimeBadge({ status, t }) {
  if (!status) return <span className={styles.runtimeUnavailable}>—</span>;
  const normalized = ["online", "degraded", "offline"].includes(status) ? status : "unknown";
  return (
    <span className={`${styles.runtimeBadge} ${styles[`runtimeBadge_${normalized}`]}`}>
      <span className={styles.dot} />
      {t(`AiMonitoringPage.modelStatus_${normalized}`)}
    </span>
  );
}

export function buildAttentionItems({ overview, runtime, overviewError, runtimeError }, t) {
  const rows = [];
  if (overviewError) rows.push({ key: "usage", tone: "critical", icon: "sync_problem", title: t("AiMonitoringPage.attentionUsageTitle"), detail: t("AiMonitoringPage.summaryLoadError"), target: "api" });
  const gateway = runtime?.gateway;
  if (runtimeError || (gateway && (gateway.status !== "available" || !gateway.readiness))) {
    rows.push({ key: "gateway", tone: "critical", icon: "cloud_off", title: t("AiMonitoringPage.attentionGatewayTitle"), detail: t("AiMonitoringPage.attentionGatewayDesc"), target: "runtime" });
  }
  const offline = runtime?.summary?.offline ?? 0;
  const degraded = runtime?.summary?.degraded ?? 0;
  if (offline + degraded > 0) rows.push({ key: "models", tone: offline > 0 ? "critical" : "warning", icon: "model_training", title: t("AiMonitoringPage.attentionModelsTitle", { count: offline + degraded }), detail: t("AiMonitoringPage.attentionModelsDesc", { offline, degraded }), target: "models" });
  const errorRate = overview?.summary?.error_rate;
  const errorDelta = overview?.comparison?.error_rate_delta;
  if (!overviewError && errorRate != null && (errorRate >= 5 || errorDelta > 0.5)) {
    rows.push({ key: "errors", tone: errorRate >= 10 ? "critical" : "warning", icon: "error_outline", title: t("AiMonitoringPage.attentionErrorRateTitle", { rate: formatPercent(errorRate) }), detail: errorDelta != null ? t("AiMonitoringPage.attentionErrorRateDesc", { delta: formatDelta(errorDelta, "pp") }) : t("AiMonitoringPage.attentionFailedCalls", { count: overview?.summary?.failed_calls ?? 0 }), target: "api-errors" });
  }
  return rows;
}

/* ── 明細的三張表（TanStack Table）──
   欄位定義放模組層級：v9 的 FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會讓整格重新掛載。
   表頭文字取 meta.headerKey 的翻譯；點模型看呼叫紀錄經 table meta 交回頁面。
   資料沒變時表格的列不會重繪，切換語言只會重繪有用 useTranslation 的元件，
   所以依語系格式化的格子（formatNumber／formatDateTime 讀 i18n.language）自己訂閱語系 */
const columnHelper = createColumnHelper();
const NUMERIC_TD = `${styles.td} ${styles.numericCell}`;
const MONO_TD = `${styles.td} ${styles.monoCell}`;

function HeaderLabel({ column }) {
  const { t } = useTranslation("ai");
  return t(column.columnDef.meta.headerKey);
}

function columnMeta(headerKey, tdClassName = styles.td, extra) {
  return { headerKey, thClassName: styles.th, tdClassName, ...extra };
}

/* 窄版收起的指標改畫在主欄底下：欄名＋值（光看「1.2s」分不出是哪個指標）；沒有值的不畫一行「—」 */
function FoldedMetricLine({ labelKey, value, format }) {
  const { t } = useTranslation("ai");
  if (value == null) return null;
  return <div className={styles.foldedLine}>{t(labelKey)} {format(value)}</div>;
}

/* ── 模型表窄版收欄（useTableFit，樣式規範「表格」規則四） ──
   表格區不夠寬時依序收起部署狀態、Tokens 總計、平均延遲、失敗率、呼叫次數；模型、Runtime 狀態永遠在。
   部署狀態（健康幾個・異常幾個）是執行狀態的細節，收到 Runtime 狀態徽章底下（數字本身看得懂，不加欄名）；
   Tokens、失敗率、延遲都是這段區間呼叫的統計，收到呼叫次數底下；手機上連呼叫次數也收，這組統計整個接在狀態底下。
   欄寬只寫在這裡：模型名稱單行截斷、全名在 title；Runtime 狀態 170px 放得下收進來的英文「Healthy 2 · Unhealthy 1」；
   呼叫次數 150px 放得下收進來的「Total Tokens 1.2M」「Avg. Latency 1.2s」。
   明細區在卡片裡（左右各少 17px 內距與框線），表格區比其他頁窄約 34px。全部 1040px：
   1440（約 970px）、1366 筆電（約 895～910px）收掉部署狀態剩 860px；1100 寬視窗（約 644px）再收 Tokens、延遲剩 630px；
   1440 開著 AI 助手（約 533px）再收失敗率剩 520px；約 500 寬（約 422px）再收呼叫次數，只剩模型、狀態 370px。
   再窄（手機約 290～350px）改成卡片：模型＋一行「呼叫次數」、Runtime 狀態徽章；部署狀態、Tokens、失敗率、延遲點卡片展開 */
const MODEL_FIT_COLUMNS = Object.freeze([
  { id: "model", width: 200 },
  { id: "runtime", width: 170 },
  { id: "deployments", width: 180, fold: 1 },
  { id: "total_calls", width: 150, fold: 5 },
  { id: "total_tokens", width: 110, fold: 2 },
  { id: "error_rate", width: 110, fold: 4 },
  { id: "avg_latency_ms", width: 120, fold: 3 },
]);

/* 卡片點開後列出的欄（三張明細表都沒有詳細頁，原地展開；呼叫次數已經寫在卡片上） */
const MODEL_CARD_DETAILS = Object.freeze(["deployments", "total_tokens", "error_rate", "avg_latency_ms"]);

/* 模型名稱多半是沒有空白的長字串（Qwen/Qwen2.5-7B-Instruct）：單行截斷，全名在 title（可點的在「查看呼叫紀錄」說明裡） */
function ModelNameCell({ row, table }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const model = row.original;
  const name = formatModelDisplay(model.model_name);
  const nameElement = !(model.total_calls > 0)
    ? <span className={styles.truncate} title={name}>{name}</span>
    : (
      <button type="button" className={styles.modelDrilldown} onClick={() => table.options.meta.onModelSelect(model.model_name)} title={t("AiMonitoringPage.viewModelCalls", { model: name })}>
        <span className={styles.modelDrilldownName}>{name}</span>
        <MIcon name="arrow_forward" size={15} />
      </button>
    );
  /* 卡片：名稱底下一行呼叫次數（這段區間有沒有人在用），其餘統計點卡片展開 */
  if (fit.cards) {
    return (
      <>
        {nameElement}
        <FoldedMetricLine labelKey="AiMonitoringPage.colCallCount" value={model.total_calls} format={formatNumber} />
      </>
    );
  }
  return nameElement;
}

function deploymentText(model, t) {
  return t("AiMonitoringPage.deploymentCount", { healthy: model.healthy_deployments, unhealthy: model.unhealthy_deployments });
}

/* 收起的 Tokens、失敗率、延遲（依欄位順序），接在呼叫次數底下；呼叫次數也收起時一起到狀態底下 */
function ModelStatLines({ model }) {
  const fit = useTableFitContext();
  return (
    <>
      {fit.isFolded("total_tokens") && <FoldedMetricLine labelKey="AiMonitoringPage.colTokensTotal" value={model.total_tokens} format={formatTokens} />}
      {fit.isFolded("error_rate") && <FoldedMetricLine labelKey="AiMonitoringPage.colFailRate" value={model.error_rate} format={formatPercent} />}
      {fit.isFolded("avg_latency_ms") && <FoldedMetricLine labelKey="AiMonitoringPage.colAvgLatency" value={model.avg_latency_ms} format={formatDuration} />}
    </>
  );
}

/* Runtime 狀態；窄版收起的部署狀態接在徽章底下，手機上呼叫次數與其他統計也接在這裡；卡片只放徽章 */
function ModelRuntimeCell({ row }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const model = row.original;
  if (fit.cards) return <ModelRuntimeBadge status={model.runtime_status} t={t} />;
  return (
    <>
      <ModelRuntimeBadge status={model.runtime_status} t={t} />
      {fit.isFolded("deployments") && model.runtime_status && (
        <div className={styles.foldedLine}>
          {model.healthy_deployments == null || model.unhealthy_deployments == null
            ? t("AiMonitoringPage.deploymentUnavailable")
            : deploymentText(model, t)}
        </div>
      )}
      {fit.isFolded("total_calls") && (
        <>
          <FoldedMetricLine labelKey="AiMonitoringPage.colCallCount" value={model.total_calls} format={formatNumber} />
          <ModelStatLines model={model} />
        </>
      )}
    </>
  );
}

function ModelDeploymentsCell({ row }) {
  const { t } = useTranslation("ai");
  const model = row.original;
  if (!model.runtime_status) return "—";
  if (model.healthy_deployments == null || model.unhealthy_deployments == null) {
    return t("AiMonitoringPage.deploymentUnavailable");
  }
  return deploymentText(model, t);
}

function ModelCallsCell({ row }) {
  useTranslation("ai");
  const model = row.original;
  return (
    <>
      {formatNumber(model.total_calls)}
      <ModelStatLines model={model} />
    </>
  );
}

/* 欄寬與收合順序在 MODEL_FIT_COLUMNS（id 要對得上） */
const modelColumns = columnHelper.columns([
  columnHelper.display({ id: "model", header: HeaderLabel, cell: ModelNameCell, meta: columnMeta("AiMonitoringPage.colModel", MONO_TD) }),
  columnHelper.display({ id: "runtime", header: HeaderLabel, cell: ModelRuntimeCell, meta: columnMeta("AiMonitoringPage.colRuntimeStatus") }),
  columnHelper.display({ id: "deployments", header: HeaderLabel, cell: ModelDeploymentsCell, meta: columnMeta("AiMonitoringPage.colDeployments") }),
  columnHelper.accessor("total_calls", { header: HeaderLabel, cell: ModelCallsCell, meta: columnMeta("AiMonitoringPage.colCallCount", NUMERIC_TD) }),
  columnHelper.accessor("total_tokens", { header: HeaderLabel, cell: ({ getValue }) => formatTokens(getValue()), meta: columnMeta("AiMonitoringPage.colTokensTotal", NUMERIC_TD) }),
  columnHelper.accessor("error_rate", { header: HeaderLabel, cell: ({ getValue }) => formatPercent(getValue()), meta: columnMeta("AiMonitoringPage.colFailRate", NUMERIC_TD) }),
  columnHelper.accessor("avg_latency_ms", { header: HeaderLabel, cell: ({ getValue }) => formatDuration(getValue()), meta: columnMeta("AiMonitoringPage.colAvgLatency", NUMERIC_TD) }),
]);

function userTotalCalls(user) {
  return (user.proxy_calls ?? 0) + (user.template_calls ?? 0);
}

function userTotalTokens(user) {
  return (user.proxy_input_tokens ?? 0) + (user.proxy_output_tokens ?? 0)
    + (user.template_input_tokens ?? 0) + (user.template_output_tokens ?? 0);
}

/* ── 使用者表窄版收欄 ──
   依序收起 Tokens 總計、平均延遲、失敗率，收到呼叫次數底下（同模型表）；使用者、呼叫次數永遠在。
   全部 710px，1366、1440 筆電都不用收；1100 寬視窗（明細區約 644px）收 Tokens 剩 600px；
   1440 開著 AI 助手（約 533px）再收延遲剩 480px；約 500 寬（約 422px）再收失敗率，只剩使用者、呼叫次數 370px。
   再窄（手機）改成卡片：使用者（姓名、Email）、右邊呼叫次數；Tokens、延遲、失敗率點卡片展開 */
const USER_FIT_COLUMNS = Object.freeze([
  { id: "user", width: 220 },
  { id: "calls", width: 150 },
  { id: "tokens", width: 110, fold: 1 },
  { id: "avg_latency_ms", width: 120, fold: 2 },
  { id: "error_rate", width: 110, fold: 3 },
]);

const USER_CARD_DETAILS = Object.freeze(["tokens", "avg_latency_ms", "error_rate"]);

/* 呼叫次數；窄版收起的 Tokens、延遲、失敗率依欄位順序接在底下。
   卡片上沒有表頭，數字前面加欄名（光看「1,234」看不出是什麼），其餘統計在卡片展開區 */
function UserCallsCell({ row }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const user = row.original;
  if (fit.cards) {
    return (
      <span className={styles.cardMetric}>
        <span className={styles.cardMetricLabel}>{t("AiMonitoringPage.colCallCount")}</span> {formatNumber(userTotalCalls(user))}
      </span>
    );
  }
  return (
    <>
      {formatNumber(userTotalCalls(user))}
      {fit.isFolded("tokens") && <FoldedMetricLine labelKey="AiMonitoringPage.colTokensTotal" value={userTotalTokens(user)} format={formatTokens} />}
      {fit.isFolded("avg_latency_ms") && <FoldedMetricLine labelKey="AiMonitoringPage.colAvgLatency" value={user.avg_latency_ms} format={formatDuration} />}
      {fit.isFolded("error_rate") && <FoldedMetricLine labelKey="AiMonitoringPage.colFailRate" value={user.error_rate} format={formatPercent} />}
    </>
  );
}

/* 欄寬與收合順序在 USER_FIT_COLUMNS（id 要對得上） */
const userColumns = columnHelper.columns([
  columnHelper.display({
    id: "user",
    header: HeaderLabel,
    cell: ({ row }) => <UserCell email={row.original.user_email} fullName={row.original.user_full_name} fallback={row.original.user_id} />,
    meta: columnMeta("AiMonitoringPage.colUser"),
  }),
  columnHelper.accessor(userTotalCalls, { id: "calls", header: HeaderLabel, cell: UserCallsCell, meta: columnMeta("AiMonitoringPage.colCallCount", NUMERIC_TD) }),
  columnHelper.accessor(userTotalTokens, { id: "tokens", header: HeaderLabel, cell: ({ getValue }) => formatTokens(getValue()), meta: columnMeta("AiMonitoringPage.colTokensTotal", NUMERIC_TD) }),
  columnHelper.accessor("avg_latency_ms", { header: HeaderLabel, cell: ({ getValue }) => formatDuration(getValue()), meta: columnMeta("AiMonitoringPage.colAvgLatency", NUMERIC_TD) }),
  columnHelper.accessor("error_rate", { header: HeaderLabel, cell: ({ getValue }) => formatPercent(getValue()), meta: columnMeta("AiMonitoringPage.colFailRate", NUMERIC_TD) }),
]);

/* ── 呼叫紀錄表（代理／範本兩個分頁共用）窄版收欄 ──
   時間（含 Request ID）是這一列的名字，跟狀態永遠在；其他欄依重要度從細節開始收：
   Token 證據 → 輸出速度 → 首 Token → 類型 → 輸出 → 輸入 → 模型 → 使用者 → 耗時。
   收到哪裡依意思分三組，同一組的值一律排在一起：
   - 誰、呼叫什麼（使用者、模型、類型）收進時間欄底下，各自單行截斷、全文在 title（Email、模型名稱不從中間折行）；
   - Token（輸出、Token 證據）先接在輸入底下，輸入也收起時整組到狀態底下（「輸入 1.2K · 輸出 345」一行＋證據）；
   - 速度（首 Token、輸出速度）先接在耗時底下，耗時也收起時整組到狀態底下。
   欄寬只寫在這裡：完整時間（英文 11/17/2026, 14:30:15）要 170px；輸入、耗時欄 140px 放得下收進來的
   「Reported upstream」「First token 350ms」；呼叫類型（contextual_help_adherence）會截斷、全文在 title。
   明細區在卡片裡，表格區比其他頁窄約 34px。全部 1560px：1440（約 970px）收到剩 950px（時間、使用者、模型、輸入、耗時、狀態）；
   1366 筆電（約 895～910px）再收輸入剩 810px；1100 寬視窗（約 644px）再收模型剩 630px；
   1440 開著 AI 助手（約 533px）再收使用者剩 470px；約 500 寬（約 422px）再收耗時，只剩時間、狀態 330px。
   再窄（手機）改成卡片：時間＋Request ID＋一行使用者、狀態徽章；模型、類型、Token、耗時與速度點卡片展開 */
const CALL_FIT_COLUMNS = Object.freeze([
  { id: "time", width: 170 },
  { id: "user", width: 160, fold: 8 },
  { id: "model", width: 180, fold: 7 },
  { id: "type", width: 140, fold: 4 },
  { id: "input", width: 140, fold: 6 },
  { id: "output", width: 80, fold: 5 },
  { id: "request_duration_ms", width: 140, fold: 9 },
  { id: "first_token_ms", width: 100, fold: 3 },
  { id: "e2e_output_tokens_per_second", width: 130, fold: 2 },
  { id: "usage", width: 160, fold: 1 },
  { id: "status", width: 160 },
]);

const CALL_CARD_DETAILS = Object.freeze([
  "model",
  "type",
  "input",
  "output",
  "request_duration_ms",
  "first_token_ms",
  "e2e_output_tokens_per_second",
  "usage",
]);

function callModelText(call) {
  return call.response_model && call.response_model !== call.model_name
    ? `${formatModelDisplay(call.model_name)} → ${formatModelDisplay(call.response_model)}`
    : formatModelDisplay(call.model_name);
}

/* 模型欄的 title：原始名稱（模型 → 實際回應的模型） */
function callModelTitle(call) {
  return [call.model_name, call.response_model].filter(Boolean).join(" → ");
}

function callTypeText(call) {
  return call.request_type ?? call.call_type ?? "—";
}

/* 時間＋Request ID；窄版收起的使用者、模型、類型依欄位順序接在底下 */
function CallTimeCell({ row }) {
  useTranslation("ai");
  const fit = useTableFitContext();
  const call = row.original;
  return (
    <>
      {formatDateTime(call.created_at)}
      {call.request_id ? <small className={`${styles.monoCell} ${styles.callRequestId}`} title={[call.request_id, call.upstream_request_id].filter(Boolean).join(" / ")}>{call.request_id.slice(0, 8)}</small> : null}
      {fit.isFolded("user") && (
        <div className={`${styles.foldedLine} ${styles.truncate}`} title={userLine(call)}>{userLine(call)}</div>
      )}
      {fit.isFolded("model") && !fit.cards && (
        <div className={`${styles.foldedLine} ${styles.truncate} ${styles.monoCell}`} title={callModelTitle(call)}>{callModelText(call)}</div>
      )}
      {fit.isFolded("type") && !fit.cards && (
        <div className={`${styles.foldedLine} ${styles.truncate}`} title={callTypeText(call)}>{callTypeText(call)}</div>
      )}
    </>
  );
}

/* 卡片展開區（cardDetail）寫全名、可換行：表格裡單行截斷是為了欄寬固定 */
function CallModelCell({ row, cardDetail }) {
  if (cardDetail) return <span className={`${styles.monoCell} ${styles.cellWrap}`}>{callModelText(row.original)}</span>;
  return <span className={styles.truncate}>{callModelText(row.original)}</span>;
}

function CallTypeCell({ row, cardDetail }) {
  const type = callTypeText(row.original);
  if (cardDetail) return <span className={styles.cellWrap}>{type}</span>;
  return <span className={styles.truncate} title={type}>{type}</span>;
}

/* Token 證據：失敗列顯示 log 錯誤代碼（原始 error_message 在 title），成功列依上游是否回報用量 */
function UsageEvidence({ call }) {
  const { t } = useTranslation("ai");
  const evidence = usageEvidence(call);
  if (evidence === null) return t("AiMonitoringPage.usageMissing");
  const ok = evidence === "success";
  return (
    <span className={`${styles.badge} ${ok ? styles.badge_success : styles.badge_danger}`} title={ok ? undefined : call.error_message ?? undefined}>
      <span className={styles.dot} />
      {evidence}
    </span>
  );
}

function CallUsageCell({ row }) {
  return <UsageEvidence call={row.original} />;
}

/* 收起的 Token 證據：值本身，緊接在 Token 數字底下才看得懂是在說 Token */
function FoldedUsageLine({ call }) {
  return <div className={styles.foldedLine}><UsageEvidence call={call} /></div>;
}

/* 輸入 Token；窄版收起的輸出、Token 證據接在底下（Token 一組排在一起） */
function CallInputCell({ row }) {
  const fit = useTableFitContext();
  const call = row.original;
  return (
    <>
      {formatTokens(call.input_tokens ?? 0)}
      {/* 卡片展開區裡輸出、Token 證據各有自己一行，不再接在輸入底下 */}
      {fit.isFolded("output") && !fit.cards && <FoldedMetricLine labelKey="AiMonitoringPage.colOutput" value={call.output_tokens ?? 0} format={formatTokens} />}
      {fit.isFolded("usage") && !fit.cards && <FoldedUsageLine call={call} />}
    </>
  );
}

/* 收起的首 Token、輸出速度（依欄位順序），接在耗時底下；耗時也收起時一起到狀態底下。
   輸出速度帶單位（tok/s）本身看得懂，不加欄名 */
function CallSpeedLines({ call }) {
  const fit = useTableFitContext();
  const rate = formatTokenRate(call.e2e_output_tokens_per_second);
  /* 卡片展開區裡首 Token、輸出速度各有自己一行 */
  if (fit.cards) return null;
  return (
    <>
      {fit.isFolded("first_token_ms") && <FoldedMetricLine labelKey="AiMonitoringPage.colFirstToken" value={call.first_token_ms} format={formatDuration} />}
      {fit.isFolded("e2e_output_tokens_per_second") && rate !== "—" && <div className={styles.foldedLine}>{rate}</div>}
    </>
  );
}

function CallDurationCell({ row }) {
  const call = row.original;
  return (
    <>
      {formatDuration(call.request_duration_ms)}
      <CallSpeedLines call={call} />
    </>
  );
}

/* 狀態；窄版輸入收起時 Token 一組（「輸入 · 輸出」一行＋證據）、耗時收起時速度一組，依欄位順序接在徽章底下 */
function CallStatusCell({ row }) {
  const { t } = useTranslation("ai");
  const fit = useTableFitContext();
  const call = row.original;
  if (fit.cards) return <StatusBadge status={call.status} />;
  return (
    <>
      <StatusBadge status={call.status} />
      {fit.isFolded("input") && (
        <div className={styles.foldedLine}>
          <span className={styles.foldedPair}>{t("AiMonitoringPage.colInput")} {formatTokens(call.input_tokens ?? 0)}</span>
          {fit.isFolded("output") && (
            <>
              {" · "}
              <span className={styles.foldedPair}>{t("AiMonitoringPage.colOutput")} {formatTokens(call.output_tokens ?? 0)}</span>
            </>
          )}
        </div>
      )}
      {fit.isFolded("input") && fit.isFolded("usage") && <FoldedUsageLine call={call} />}
      {fit.isFolded("request_duration_ms") && (
        <>
          <FoldedMetricLine labelKey="AiMonitoringPage.colDuration" value={call.request_duration_ms} format={formatDuration} />
          <CallSpeedLines call={call} />
        </>
      )}
    </>
  );
}

/* 欄寬與收合順序在 CALL_FIT_COLUMNS（id 要對得上） */
const callColumns = columnHelper.columns([
  columnHelper.display({ id: "time", header: HeaderLabel, cell: CallTimeCell, meta: columnMeta("AiMonitoringPage.colTime") }),
  columnHelper.display({
    id: "user",
    header: HeaderLabel,
    cell: ({ row }) => <UserCell email={row.original.user_email} fullName={row.original.user_full_name} fallback={row.original.user_id} />,
    meta: columnMeta("AiMonitoringPage.colUser"),
  }),
  columnHelper.display({
    id: "model",
    header: HeaderLabel,
    cell: CallModelCell,
    /* td 的 title 依列決定（模型 → 實際回應的模型） */
    meta: columnMeta("AiMonitoringPage.colModel", MONO_TD, {
      tdProps: (row) => ({ title: callModelTitle(row.original) }),
    }),
  }),
  columnHelper.display({ id: "type", header: HeaderLabel, cell: CallTypeCell, meta: columnMeta("AiMonitoringPage.colType") }),
  columnHelper.display({ id: "input", header: HeaderLabel, cell: CallInputCell, meta: columnMeta("AiMonitoringPage.colInput", NUMERIC_TD) }),
  columnHelper.display({ id: "output", header: HeaderLabel, cell: ({ row }) => formatTokens(row.original.output_tokens ?? 0), meta: columnMeta("AiMonitoringPage.colOutput", NUMERIC_TD) }),
  columnHelper.accessor("request_duration_ms", { header: HeaderLabel, cell: CallDurationCell, meta: columnMeta("AiMonitoringPage.colDuration", NUMERIC_TD) }),
  columnHelper.accessor("first_token_ms", { header: HeaderLabel, cell: ({ getValue }) => formatDuration(getValue()), meta: columnMeta("AiMonitoringPage.colFirstToken", NUMERIC_TD) }),
  columnHelper.accessor("e2e_output_tokens_per_second", { header: HeaderLabel, cell: ({ getValue }) => formatTokenRate(getValue()), meta: columnMeta("AiMonitoringPage.colOutputRate", NUMERIC_TD) }),
  columnHelper.display({ id: "usage", header: HeaderLabel, cell: CallUsageCell, meta: columnMeta("AiMonitoringPage.colUsageEvidence") }),
  columnHelper.display({ id: "status", header: HeaderLabel, cell: CallStatusCell, meta: columnMeta("AiMonitoringPage.colStatus") }),
]);

const detailRowClassName = () => styles.tr;

/* 三張表各自量自己的表格區（useTableFit 的 ref 掛在 .tableWrap） */
function ModelsTable({ models, onModelSelect }) {
  const table = useTable({
    features: baseFeatures,
    columns: modelColumns,
    data: models,
    getRowId: (model) => `${model.model_name}:${model.runtime_name ?? "usage"}`,
    meta: { onModelSelect },
  });
  const fit = useTableFit(MODEL_FIT_COLUMNS);
  return (
    <div ref={fit.ref} className={styles.tableWrap}>
      <DataTable table={table} fit={fit} cardDetails={MODEL_CARD_DETAILS} className={styles.table} rowClassName={detailRowClassName} />
    </div>
  );
}

function UsersTable({ users }) {
  const table = useTable({ features: baseFeatures, columns: userColumns, data: users, getRowId: (user) => String(user.user_id) });
  const fit = useTableFit(USER_FIT_COLUMNS);
  return (
    <div ref={fit.ref} className={styles.tableWrap}>
      <DataTable table={table} fit={fit} cardDetails={USER_CARD_DETAILS} className={styles.table} rowClassName={detailRowClassName} />
    </div>
  );
}

function CallsTable({ calls }) {
  const table = useTable({ features: baseFeatures, columns: callColumns, data: calls, getRowId: (call) => String(call.id) });
  const fit = useTableFit(CALL_FIT_COLUMNS);
  return (
    <div ref={fit.ref} className={styles.tableWrap}>
      <DataTable table={table} fit={fit} cardDetails={CALL_CARD_DETAILS} className={styles.table} rowClassName={detailRowClassName} />
    </div>
  );
}

function DetailTable({ tab, calls, users, modelRows, query, statusFilter, onModelSelect, onClearFilters, onRetry, t }) {
  /* 這個分頁的資料還沒拿到就失敗：顯示錯誤＋重試，不要顯示成「沒有資料」 */
  if (onRetry) return <ErrorState onRetry={onRetry} />;
  const q = query.trim().toLowerCase();
  /* 搜尋或狀態篩選把資料濾光時，空狀態給一顆清除鈕；本來就沒資料則只說明 */
  const statusFiltered = tab === "proxy" && statusFilter !== "all";
  const clearAction = q || statusFiltered ? (
    <button type="button" className={styles.btnSecondary} onClick={onClearFilters}>
      <MIcon name={statusFiltered ? "filter_alt_off" : "search_off"} size={16} />
      {t(statusFiltered ? "EmptyState.clearFilters" : "EmptyState.clearSearch", { ns: "common" })}
    </button>
  ) : undefined;

  if (tab === "models") {
    const visibleModels = modelRows.filter((model) => (
      !q
      || model.model_name.toLowerCase().includes(q)
      || (model.runtime_name ?? "").toLowerCase().includes(q)
      || (model.runtime_status ?? "").toLowerCase().includes(q)
    ));
    if (!visibleModels.length) return <EmptyState icon="model_training" title={t("AiMonitoringPage.emptyModelBreakdown")} action={clearAction} />;
    return <ModelsTable models={visibleModels} onModelSelect={onModelSelect} />;
  }

  if (tab === "users") {
    const visibleUsers = (users ?? []).filter((user) => {
      if (!q) return true;
      return (user.user_email ?? "").toLowerCase().includes(q)
        || (user.user_full_name ?? "").toLowerCase().includes(q);
    });
    if (!visibleUsers.length) return <EmptyState icon="groups" title={t("AiMonitoringPage.emptyUsersTitle")} action={clearAction} />;
    return <UsersTable users={visibleUsers} />;
  }

  /* 狀態篩選交給後端（查詢帶 status），這裡只做文字搜尋：本來就只拿到最新 100 筆，
     在瀏覽器裡再按狀態濾一次會把「最新 100 筆都成功、失敗在更舊的」誤說成沒有紀錄 */
  const visibleCalls = (calls ?? []).filter((call) => {
    if (!q) return true;
    return (call.user_email ?? "").toLowerCase().includes(q)
      || (call.user_full_name ?? "").toLowerCase().includes(q)
      || (call.model_name ?? "").toLowerCase().includes(q)
      || (call.request_type ?? call.call_type ?? "").toLowerCase().includes(q)
      || (call.preset ?? "").toLowerCase().includes(q)
      || (call.request_id ?? "").toLowerCase().includes(q);
  });

  if (!visibleCalls.length) return <EmptyState icon="analytics" title={t("AiMonitoringPage.emptyCallsTitle")} action={clearAction} />;
  return <CallsTable calls={visibleCalls} />;
}

export default function AiMonitoringPage() {
  const { t } = useTranslation("ai");
  const toast = useToast();
  const [preset, setPreset] = useState("7d");
  const [trendMetric, setTrendMetric] = useState("calls");
  const [detailTab, setDetailTab] = useState("models");
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  /* 從模型表點進來的模型：交給後端 model_name 篩選，搜尋框裡留著同一字串只是讓人看得見；
     使用者改搜尋框或換分頁就回到自由文字搜尋 */
  const [drillModel, setDrillModel] = useState(null);
  const [detailFocusRequest, setDetailFocusRequest] = useState(0);
  /* 監控 stack 有啟用且目前是管理員才顯示「SkyLab AI」儀表板連結（查詢失敗或 403 就不顯示）；
     同一支 API 會設定 Grafana 免密碼登入的 cookie，頁面開著時定期續期 */
  const [grafanaUrl, setGrafanaUrl] = useState(null);
  const [exporting, setExporting] = useState(false);
  const detailSectionRef = useRef(null);

  /* 五份資料各走一個 TanStack Query，背景 30 秒刷新、分頁隱藏時暫停。
     區間相關的四份以 preset 為 key（起訖在每次抓取時才算，刷新會跟著現在往前滑）：
     快速切換區間時較慢的舊區間回應只會進舊 key，不會蓋掉新區間；換區間時先沿用上一個區間的資料。
     總覽、執行狀態與明細各自獨立：慢或連不上的 gateway 不會讓已到的用量資料卡在載入畫面。 */
  /* 狀態篩選只屬於金鑰 API 分頁，帶進那份查詢交給後端：後端 status 還有 cancelled（用戶端中途
     斷線、後端關閉），所以「失敗」要送 failed（所有非成功的狀態），只送 error 會漏掉已取消的呼叫。
     只在瀏覽器裡對最新 100 筆濾的話，最新 100 筆都成功時失敗篩選會誤說成沒有紀錄。
     Template 分頁沒有這個控制，查詢不帶 status，免得金鑰 API 選的篩選看不見地套到它上面；
     模型下鑽兩邊都帶 modelName，免得 Template 分頁只在最新 100 筆裡找 */
  const statusParam = statusFilter === "all" ? undefined : statusFilter === "error" ? "failed" : statusFilter;
  const overviewQuery = useAiMonitoringOverviewQuery({ preset, bucket: presetToBucket(preset), compare: true, source: "all" });
  const runtimeQuery = useAiMonitoringRuntimeQuery();
  const proxyQuery = useAiProxyCallsQuery({
    preset,
    limit: 100,
    ...(statusParam ? { status: statusParam } : {}),
    ...(drillModel ? { modelName: drillModel } : {}),
  });
  const templateQuery = useAiTemplateCallsQuery({
    preset,
    limit: 100,
    ...(drillModel ? { modelName: drillModel } : {}),
  });
  const usersQuery = useAiUsersUsageQuery({ preset, limit: 100, source: "all" });

  /* keepPreviousData 換篩選時會先顯示上一個篩選的清單：用最後一次成功載入時的篩選
     記下來，和目前的篩選不同時視為換篩選中（明細區顯示載入中、分頁數字顯示「—」），
     只換區間時沿用上一個區間的清單。state 記下來而非在 render 期間讀 ref，
     免得 React Compiler 整個略過這個元件 */
  const [lastLoadedCallFilters, setLastLoadedCallFilters] = useState({ proxy: null, template: null });
  useEffect(() => {
    if (proxyQuery.isPlaceholderData || !proxyQuery.data) return;
    setLastLoadedCallFilters((prev) => {
      if (prev.proxy?.status === statusParam && prev.proxy?.modelName === drillModel) return prev;
      return { ...prev, proxy: { status: statusParam, modelName: drillModel } };
    });
  }, [proxyQuery.isPlaceholderData, proxyQuery.data, statusParam, drillModel]);
  useEffect(() => {
    if (templateQuery.isPlaceholderData || !templateQuery.data) return;
    setLastLoadedCallFilters((prev) => {
      if (prev.template?.modelName === drillModel) return prev;
      return { ...prev, template: { modelName: drillModel } };
    });
  }, [templateQuery.isPlaceholderData, templateQuery.data, drillModel]);
  const proxyFilterPending = Boolean(
    proxyQuery.isPlaceholderData
      && lastLoadedCallFilters.proxy
      && (lastLoadedCallFilters.proxy.status !== statusParam || lastLoadedCallFilters.proxy.modelName !== drillModel),
  );
  const templateFilterPending = Boolean(
    templateQuery.isPlaceholderData
      && lastLoadedCallFilters.template
      && lastLoadedCallFilters.template.modelName !== drillModel,
  );

  /* 還沒資料時 v5 每次重抓都把 status 改回 pending、清掉 error，直接看 isPending／isError 會在首載失敗後的
     每次背景重試閃回載入中、告警列一亮一滅；useQueryView 在重試期間維持失敗 */
  const overviewView = useQueryView(overviewQuery);
  const runtimeView = useQueryView(runtimeQuery);
  const proxyView = useQueryView(proxyQuery);
  const templateView = useQueryView(templateQuery);
  const usersView = useQueryView(usersQuery);
  /* view 有錯誤時一律視為沒有資料：keepPreviousData 在背景重試的 pending 期間會把上一個
     區間的資料當佔位資料填回 query.data，直接看 data 會讓指標卡、趨勢圖與明細在重試時
     閃回舊區間、錯誤旗標也跟著熄滅再亮 */
  const overview = overviewView.error ? null : (overviewQuery.data ?? null);
  const runtime = runtimeView.error ? null : (runtimeQuery.data ?? null);
  const overviewLoading = overviewView.loading;
  const runtimeLoading = runtimeView.loading;
  /* 失敗旗標：有真實資料時最近一次重抓失敗就亮（沿用畫面上的舊資料），下一次成功才熄；
     沒資料時 view.error 在背景重試期間不會先清掉 */
  const overviewError = Boolean(overviewView.error) || overviewQuery.isError;
  const runtimeError = Boolean(runtimeView.error) || runtimeQuery.isError;
  const proxyCalls = listRows(proxyQuery, proxyView);
  const templateCalls = listRows(templateQuery, templateView);
  const users = listRows(usersQuery, usersView);
  const counts = {
    proxy: listCount(proxyQuery, proxyView),
    template: listCount(templateQuery, templateView),
    users: listCount(usersQuery, usersView),
  };
  /* 明細分頁各自看自己的資料：模型分頁合併總覽與執行狀態，明細三份先到也不能讓它提早畫出空狀態或 0 */
  const detailLoadingByTab = {
    models: overviewView.loading || runtimeView.loading,
    /* 有錯誤時不算換篩選中：背景重抓的佔位資料會讓 proxyFilterPending／templateFilterPending
       變回 true，錯誤畫面不該閃回載入中；按重試時 view.error 先清掉，這裡才回到載入中 */
    proxy: proxyView.loading || (proxyFilterPending && !proxyView.error),
    template: templateView.loading || (templateFilterPending && !templateView.error),
    users: usersView.loading,
  };
  const detailLoading = detailLoadingByTab[detailTab];
  /* 最後一次有回應（成功或失敗）的時間 */
  const lastUpdatedAt = Math.max(
    ...[overviewQuery, runtimeQuery, proxyQuery, templateQuery, usersQuery]
      .map((q) => Math.max(q.dataUpdatedAt, q.errorUpdatedAt)),
  );
  const lastUpdated = lastUpdatedAt > 0 ? new Date(lastUpdatedAt) : null;

  /* 這個區間的總覽一筆都還沒拿到就失敗才跳 toast（與原本的前景載入相同）；背景刷新失敗只亮告警列。
     useQueryView 的錯誤在背景重試期間不會先清掉再出現，同一個區間只提示一次，換區間又失敗才再提示 */
  const overviewFailedWithoutData = Boolean(overviewView.error);
  useEffect(() => {
    if (overviewFailedWithoutData) toast.error(t("AiMonitoringPage.loadError"));
  }, [overviewFailedWithoutData, toast, t]);

  const overviewReady = overview !== null;
  const modelRows = useMemo(
    /* overview 為 null（還沒拿到或失敗）時用量未知，合併時填 null 而不是 0；
       /health 探測失敗（deployment_health_available 為 false）時部署數同理填 null */
    () => mergeModelRows(
      overview?.model_breakdown,
      runtime?.models,
      overviewReady,
      runtime?.deployment_health_available !== false,
    ),
    [overview?.model_breakdown, overviewReady, runtime?.models, runtime?.deployment_health_available],
  );

  /* 明細各分頁的資料一筆都還沒拿到就失敗時給重試（分頁數字顯示「—」）；有舊資料就照常顯示，告警列會提示。
     模型分頁合併總覽與執行狀態兩份，任一份有列就顯示，兩份都沒列且有失敗才算失敗、重試失敗的那份。
     只看 view.error：佔位資料期間 query.data 仍有舊區間的資料，用 data 判斷會讓錯誤畫面
     在重試時閃回舊清單 */
  const failedRetry = (view) => (view.error ? view.retry : null);
  const modelRetries = [failedRetry(overviewView), failedRetry(runtimeView)].filter(Boolean);
  const detailRetry = {
    models: modelRows.length === 0 && modelRetries.length ? () => modelRetries.forEach((retry) => retry()) : null,
    proxy: failedRetry(proxyView),
    template: failedRetry(templateView),
    users: failedRetry(usersView),
  };

  const PRESETS = [
    { value: "7d", label: t("AiMonitoringPage.preset7d") },
    { value: "30d", label: t("AiMonitoringPage.preset30d") },
    { value: "90d", label: t("AiMonitoringPage.preset90d") },
  ];
  const DETAIL_TABS = [
    { key: "models", label: t("AiMonitoringPage.tabModels"), icon: "model_training", count: modelRows.length, buttonProps: { "data-guide-tab": "ai-monitoring-models" } },
    { key: "proxy", label: t("AiMonitoringPage.tabProxy"), icon: "swap_horiz", count: counts.proxy, buttonProps: { "data-guide-tab": "ai-monitoring-proxy" } },
    { key: "template", label: t("AiMonitoringPage.tabTemplate"), icon: "smart_toy", count: counts.template, buttonProps: { "data-guide-tab": "ai-monitoring-template" } },
    { key: "users", label: t("AiMonitoringPage.tabUsers"), icon: "groups", count: counts.users, buttonProps: { "data-guide-tab": "ai-monitoring-users" } },
  ];
  const STATUS_FILTERS = [
    { value: "all", label: t("AiMonitoringPage.statusFilterAll") },
    { value: "success", label: t("AiMonitoringPage.statusSuccess") },
    { value: "error", label: t("AiMonitoringPage.statusFail") },
  ];
  const TREND_OPTIONS = [
    { value: "calls", label: t("AiMonitoringPage.chartCalls") },
    { value: "tokens", label: t("AiMonitoringPage.chartTokens") },
    { value: "failed", label: t("AiMonitoringPage.chartFailed") },
    { value: "error", label: t("AiMonitoringPage.chartErrorRate") },
    { value: "latency", label: t("AiMonitoringPage.chartLatency") },
  ];

  useEffect(() => {
    const controller = new AbortController();
    const refresh = () =>
      MonitoringService.createGrafanaSession({ signal: controller.signal })
        .then((link) =>
          setGrafanaUrl(link?.enabled && link.url ? `${link.url.replace(/\/+$/, "")}/d/skylab-ai` : null),
        )
        .catch(() => {});
    refresh();
    const timer = setInterval(refresh, 30 * 60_000);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, []);

  /* 只在點告警要求聚焦時捲一次：分頁與狀態篩選的 setState 與 detailFocusRequest 在同一次事件一起提交，
     effect 執行時分頁已經換好，不必再依賴它們，否則之後每換一次分頁或篩選都會再捲 */
  useEffect(() => {
    if (!detailFocusRequest) return undefined;
    const frame = window.requestAnimationFrame(() => {
      detailSectionRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [detailFocusRequest]);

  const summary = overview?.summary;
  const comparison = overview?.comparison;
  const attentionItems = useMemo(
    () => buildAttentionItems({ overview, runtime, overviewError, runtimeError }, t),
    [overview, runtime, overviewError, runtimeError, t],
  );
  const detailPlaceholder = detailTab === "users"
    ? t("AiMonitoringPage.searchPlaceholderUsers")
    : detailTab === "models" ? t("AiMonitoringPage.searchPlaceholderModels") : t("AiMonitoringPage.searchPlaceholderCalls");

  async function handleExport() {
    if (exporting) return;
    /* 沿用目前的區間（點下時才換算，跟查詢一樣跟著「現在」往前滑），
       以及明細目前的狀態與模型篩選；搜尋框是表格內部的文字篩選，不套進匯出 */
    const exportParams = {
      ...presetToRange(preset),
      source: "all",
      /* 匯出同樣要把「失敗」送 failed，否則已取消的呼叫不會匯出、和總覽的失敗數不符 */
      ...(statusFilter !== "all" ? { status: statusFilter === "error" ? "failed" : statusFilter } : {}),
      ...(drillModel ? { modelName: drillModel } : {}),
    };
    setExporting(true);
    try {
      const blob = await AiMonitoringService.exportCsv(exportParams);
      downloadBlob(blob, exportFileName());
      toast.success(t("AiMonitoringPage.toastExported"));
    } catch (err) {
      toast.error(err?.message ?? t("AiMonitoringPage.toastExportFailed"));
    }
    setExporting(false);
  }

  const selectModel = (modelName) => {
    /* 模型表的用量同時含金鑰 API 與平台內建功能：判斷要用總覽的逐來源計數，
       不能看已載入的最新 100 筆明細——只有內建功能用過、但紀錄不在最新 100 筆裡的模型
       仍要開 Template 分頁，否則會跳到金鑰 API 分頁看到空狀態；找不到計數時預設金鑰 API */
    const breakdown = (overview?.model_breakdown ?? []).find((entry) => entry.model_name === modelName)
      ?? (overview?.model_breakdown ?? []).find((entry) => modelKey(entry.model_name) === modelKey(modelName));
    const onlyTemplateCalls = breakdown != null && (breakdown.proxy_calls ?? 0) === 0 && (breakdown.template_calls ?? 0) > 0;
    setDetailTab(onlyTemplateCalls ? "template" : "proxy");
    setStatusFilter("all");
    setQuery(modelName);
    /* 模型篩選交給後端：只在最新 100 筆裡找的話，使用次數少的模型點進去常常一筆都沒有 */
    setDrillModel(modelName);
  };

  const openAttention = (target) => {
    /* AI Gateway（LiteLLM／vLLM）就緒狀態看的是本頁模型分頁的執行狀態；
       /gateway 是網路 Gateway VM（nginx），跟這個告警無關 */
    if (target === "models" || target === "runtime") {
      setDetailTab("models");
      setStatusFilter("all");
    } else {
      setDetailTab("proxy");
      setStatusFilter(target === "api-errors" ? "error" : "all");
    }
    setQuery("");
    /* 告警跳轉是新的篩選：清掉模型下鑽，否則查詢還帶著上一個模型的 modelName */
    setDrillModel(null);
    setDetailFocusRequest((current) => current + 1);
  };

  return (
    <div className={styles.page}>
      <PageHeader title={t("AiMonitoringPage.pageTitle")}>
        <div className={styles.pageActions}>
          <div className={styles.refreshMeta}>
            <span className={styles.refreshDot} />
            <span>{lastUpdated ? t("AiMonitoringPage.lastUpdated", { time: formatTime(lastUpdated, "—", { seconds: true }) }) : t("AiMonitoringPage.waitingForData")}</span>
          </div>
          <SegmentedControl
            options={PRESETS}
            value={preset}
            onChange={setPreset}
            ariaLabel={t("AiMonitoringPage.rangeLabel")}
          />
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={handleExport}
            disabled={exporting}
            data-guide="ai-monitoring-export"
          >
            <MIcon name="download" size={16} />
            {exporting ? t("AiMonitoringPage.exporting") : t("AiMonitoringPage.exportCsv")}
          </button>
          {grafanaUrl && (
            <a className={styles.linkBtn} href={grafanaUrl} target="_blank" rel="noopener noreferrer">
              <MIcon name="open_in_new" size={16} />
              {t("AiMonitoringPage.openGrafana")}
            </a>
          )}
        </div>
      </PageHeader>

      <section className={styles.metricRow} data-guide="ai-monitoring-metrics" aria-label={t("AiMonitoringPage.summaryTitle")}>
        <MetricCard
          icon="swap_calls"
          tone="primary"
          label={t("AiMonitoringPage.statCallCount")}
          value={summary ? formatNumber(summary.total_calls) : "—"}
          detail={t("AiMonitoringPage.previousPeriod")}
          delta={comparison ? formatDelta(comparison.total_calls_percent) : null}
          deltaTone={comparison?.total_calls_percent > 0 ? "neutral" : "positive"}
        />
        <MetricCard
          icon="data_usage"
          tone="info"
          label={t("AiMonitoringPage.statTokensTotal")}
          value={formatTokens(summary?.total_tokens)}
          detail={t("AiMonitoringPage.currentPeriod")}
        />
        <MetricCard
          icon="error_outline"
          tone="danger"
          label={t("AiMonitoringPage.statErrorRate")}
          value={formatPercent(summary?.error_rate)}
          detail={t("AiMonitoringPage.previousPeriod")}
          delta={comparison ? formatDelta(comparison.error_rate_delta, "pp") : null}
          deltaTone={comparison?.error_rate_delta > 0 ? "danger" : "positive"}
        />
        <MetricCard
          icon="groups"
          tone="success"
          label={t("AiMonitoringPage.activeUsers")}
          value={formatNumber(summary?.active_users)}
          detail={t("AiMonitoringPage.currentPeriod")}
        />
      </section>

      <section className={`${styles.primaryGrid} ${!overviewLoading && !runtimeLoading && attentionItems.length === 0 ? styles.primaryGridSingle : ""}`}>
        <div className={`${styles.panel} ${styles.trendPanel}`} data-guide="ai-monitoring-trend">
          <div className={styles.panelHeader}>
            <div>
              <h2 className={styles.panelTitle}><MIcon name="timeline" size={18} />{t("AiMonitoringPage.trendTitle")}</h2>
            </div>
            <div className={styles.trendMeta}>
              <SegmentedControl options={TREND_OPTIONS} value={trendMetric} onChange={setTrendMetric} ariaLabel={t("AiMonitoringPage.trendMetricLabel")} />
            </div>
          </div>
          <TrendChart series={overview?.series} bucket={overview?.bucket ?? presetToBucket(preset)} loading={overviewLoading} metric={trendMetric} t={t} startDate={overview?.start_date} endDate={overview?.end_date} />
        </div>
        {(overviewLoading || runtimeLoading || attentionItems.length > 0) && (
          <CompactHealthPanel items={attentionItems} loading={overviewLoading || runtimeLoading} t={t} onOpen={openAttention} />
        )}
      </section>

      <section ref={detailSectionRef} id="monitoring-details" className={styles.detailSection} data-guide="ai-monitoring-detail" aria-labelledby="detail-heading">
        <div className={styles.detailHeader}>
          <h2 id="detail-heading" className={styles.panelTitle}><MIcon name="receipt_long" size={18} />{t("AiMonitoringPage.detailTitle")}</h2>
        </div>
        {/* 篩選與搜尋只作用在分頁下方的表格，跟分頁放同一排（靠右）；放不下時整組換到分頁下一行 */}
        <div className={styles.detailBar}>
          <Tabs
            options={DETAIL_TABS.map((item) => ({
              value: item.key,
              label: item.label,
              icon: item.icon,
              badge: (detailRetry[item.key] || detailLoadingByTab[item.key]) ? "—" : formatNumber(item.count),
              buttonProps: item.buttonProps,
            }))}
            value={detailTab}
            onChange={(key) => { setDetailTab(key); setQuery(""); setDrillModel(null); setStatusFilter("all"); }}
            ariaLabel={t("AiMonitoringPage.detailTitle")}
          />
          <div className={styles.detailToolbar}>
            {detailTab === "proxy" ? (
              <SegmentedControl
                options={STATUS_FILTERS}
                value={statusFilter}
                onChange={setStatusFilter}
                ariaLabel={t("AiMonitoringPage.statusFilterLabel")}
              />
            ) : null}
            <ToolbarSearch value={query} onChange={(value) => { setQuery(value); setDrillModel(null); }} placeholder={detailPlaceholder} clearable className={styles.detailSearch} />
          </div>
        </div>
        <div className={styles.detailContent}>
          {(detailTab === "proxy" || detailTab === "template")
            && !detailLoading
            && !detailRetry[detailTab]
            && counts[detailTab] > (detailTab === "template" ? templateCalls.length : proxyCalls.length) ? (
            <p className={styles.detailDescription}>
              {t("AiMonitoringPage.latestOnlyNotice", {
                shown: formatNumber(detailTab === "template" ? templateCalls.length : proxyCalls.length),
                total: formatNumber(counts[detailTab]),
              })}
            </p>
          ) : null}
          {detailLoading ? <LoadingState /> : <DetailTable tab={detailTab} calls={detailTab === "template" ? templateCalls : proxyCalls} users={users} modelRows={modelRows} query={query} statusFilter={statusFilter} onModelSelect={selectModel} onClearFilters={() => { setQuery(""); setStatusFilter("all"); setDrillModel(null); }} onRetry={detailRetry[detailTab]} t={t} />}
        </div>
      </section>
    </div>
  );
}
