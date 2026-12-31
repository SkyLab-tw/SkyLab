import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import styles from "./ResourceDetailPage.module.scss";
import MIcon from "../../../../components/MIcon";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import RrdChart from "../../../../components/RrdChart/RrdChart";
import SegmentedControl from "../../../../components/SegmentedControl/SegmentedControl";
import { isNotFound } from "../../../../services/api";
import { useCurrentStatsQuery, useLoadError, useResourceStatsQuery } from "../../../../queries/resourceDetail";
import { formatDate, formatShortDateTime, formatTime } from "../../../../utils/formatDate";

const TIMEFRAMES = [
  { value: "hour",  labelKey: "MonitoringTab.timeframeHour" },
  { value: "day",   labelKey: "MonitoringTab.timeframeDay" },
  { value: "week",  labelKey: "MonitoringTab.timeframeWeek" },
  { value: "month", labelKey: "MonitoringTab.timeframeMonth" },
  { value: "year",  labelKey: "MonitoringTab.timeframeYear" },
];

const CHART_TABS = [
  { key: "cpu",     label: "CPU" },
  { key: "memory",  labelKey: "MonitoringTab.memory" },
  { key: "network", labelKey: "MonitoringTab.network" },
];

function formatBytes(bytes) {
  if (!bytes) return "0 B";
  const gb = bytes / 1024 ** 3;
  if (gb >= 1) return `${gb.toFixed(2)} GB`;
  const mb = bytes / 1024 ** 2;
  return `${mb.toFixed(2)} MB`;
}

/* 橫跨多天的範圍要帶日期，否則刻度與提示框只剩時分、同一時刻會重複出現 */
function formatChartTime(timestampMs, timeframe) {
  switch (timeframe) {
    case "hour":
      return formatTime(timestampMs);
    case "year":
      return formatDate(timestampMs);
    default:
      return formatShortDateTime(timestampMs);
  }
}

export function StatCard({ title, pct, detail, icon }) {
  const num = Number.parseFloat(pct);
  const hasPct = pct != null && Number.isFinite(num);
  return (
    <div className={styles.statCard}>
      <div className={styles.overviewTop}>
        <div className={styles.overviewInfo}>
          <span className={styles.factLabel}>{title}</span>
          <span className={styles.statPct}>
            {hasPct ? pct : "—"}
            {hasPct && <span className={styles.mutedText}>%</span>}
          </span>
          <span className={styles.mutedText}>{detail}</span>
        </div>
        <span className={styles.specIcon}>
          <MIcon name={icon} size={18} />
        </span>
      </div>
      {hasPct && (
        <div className={styles.usageBar}>
          <div
            className={`${styles.usageFill} ${num >= 90 ? styles.usageFill_danger : ""}`}
            style={{ width: `${Math.min(num, 100)}%` }}
          />
        </div>
      )}
    </div>
  );
}

export default function MonitoringTab({ vmid, toolbar }) {
  const { t } = useTranslation("personal");
  const [timeframe, setTimeframe] = useState("hour");
  const [chartTab, setChartTab] = useState("cpu");

  /* 即時狀態：每 5 秒輪詢（分頁隱藏時暫停）。已經有資料時背景失敗保留畫面；
     還沒拿到任何即時資料就失敗才顯示錯誤，輪詢照常進行，之後成功會自動恢復 */
  const currentQuery = useCurrentStatsQuery(vmid);
  const current = currentQuery.data ?? null;
  /* 背景輪詢重試期間維持錯誤畫面（不會每 5 秒閃一下轉圈圈），按重試才回到載入中 */
  const { error: currentError, retry: retryCurrent } = useLoadError(currentQuery);

  /* RRD 趨勢：每 30 秒輪詢；換時間範圍時先沿用上一段。
     這個範圍自己失敗時不要拿佔位資料畫圖（那是上一個範圍的曲線），在圖表區顯示錯誤與重試 */
  const rrdQuery = useResourceStatsQuery(vmid, timeframe);
  const { error: rrdError, retry: retryRrd } = useLoadError(rrdQuery);
  const rrd = rrdError ? undefined : rrdQuery.data;
  /* 佔位資料仍屬於上一個範圍，時間格式要跟著資料的範圍，不要跟著剛切的選項 */
  const [chartTimeframe, setChartTimeframe] = useState("hour");
  useEffect(() => {
    if (!rrdQuery.isPlaceholderData) setChartTimeframe(timeframe);
  }, [rrdQuery.isPlaceholderData, timeframe]);

  if (!current) {
    if (currentError) {
      if (isNotFound(currentError)) return <NotFoundState />;
      return <ErrorState onRetry={retryCurrent} />;
    }
    return <LoadingState text={t("MonitoringTab.loadingData")} />;
  }

  const cpuPct = current.cpu ? (current.cpu * 100).toFixed(2) : "0.00";
  const memPct =
    current.mem && current.maxmem
      ? ((current.mem / current.maxmem) * 100).toFixed(2)
      : "0.00";
  /* VM 的 status/current 不回報磁碟用量（disk 為 0），不能當成真的讀數畫成 0% */
  const diskPct =
    current.disk && current.maxdisk
      ? ((current.disk / current.maxdisk) * 100).toFixed(2)
      : null;
  const diskDetail = diskPct == null
    ? (current.maxdisk
      ? t("MonitoringTab.diskAllocated", { size: formatBytes(current.maxdisk) })
      : t("OverviewTab.noDiskData"))
    : `${formatBytes(current.disk)} / ${formatBytes(current.maxdisk)}`;

  const chartData = (rrd ?? [])
    .filter((p) => typeof p.time === "number")
    .map((p) => ({
      time: formatChartTime(p.time * 1000, chartTimeframe),
      cpu: p.cpu != null ? Number((p.cpu * 100).toFixed(2)) : null,
      memory:
        p.mem != null && p.maxmem ? Number(((p.mem / p.maxmem) * 100).toFixed(2)) : null,
      netinKB: p.netin != null ? Number((p.netin / 1024).toFixed(2)) : null,
      netoutKB: p.netout != null ? Number((p.netout / 1024).toFixed(2)) : null,
    }));

  // 網路單位自適應（KB/s / MB/s）：RRD 的 netin／netout 是每秒速率，不是累計量
  const maxNetKB = Math.max(
    ...chartData.map((d) => Math.max(d.netinKB ?? 0, d.netoutKB ?? 0)),
    0,
  );
  const useNetMB = maxNetKB >= 500;
  const netUnit = useNetMB ? "MB/s" : "KB/s";
  const netChartData = chartData.map((d) => ({
    ...d,
    netin: d.netinKB != null ? Number((d.netinKB / (useNetMB ? 1024 : 1)).toFixed(2)) : null,
    netout:
      d.netoutKB != null ? Number((d.netoutKB / (useNetMB ? 1024 : 1)).toFixed(2)) : null,
  }));

  return (
    <div className={styles.tabStack}>
      {/* 時間範圍切換 portal 到分頁列右側的工具槽，與分頁切換器同列 */}
      {toolbar && createPortal(
        <SegmentedControl
          className={styles.segmentScroll}
          options={TIMEFRAMES.map((tf) => ({ value: tf.value, label: t(tf.labelKey) }))}
          value={timeframe}
          onChange={setTimeframe}
          ariaLabel={t("MonitoringTab.timeframeAria")}
        />,
        toolbar,
      )}

      {/* 即時狀態卡片 */}
      <div className={styles.statGrid}>
        <StatCard
          title={t("MonitoringTab.cpuUsage")}
          pct={cpuPct}
          detail={t("MonitoringTab.coresDetail", { count: current.maxcpu ?? "—" })}
          icon="memory"
        />
        <StatCard
          title={t("MonitoringTab.memory")}
          pct={memPct}
          detail={`${formatBytes(current.mem)} / ${formatBytes(current.maxmem)}`}
          icon="sd_card"
        />
        <StatCard
          title={t("MonitoringTab.disk")}
          pct={diskPct}
          detail={diskDetail}
          icon="storage"
        />
        <div className={styles.statCard}>
          <div className={styles.overviewTop}>
            <div className={styles.overviewInfo}>
              <span className={styles.factLabel}>{t("MonitoringTab.network")}</span>
              <span className={styles.netLine}>↓ {formatBytes(current.netin)}</span>
              <span className={styles.netLine}>↑ {formatBytes(current.netout)}</span>
            </div>
            <span className={styles.specIcon}>
              <MIcon name="swap_vert" size={18} />
            </span>
          </div>
        </div>
      </div>

      {/* 歷史趨勢 */}
      <div className={styles.card}>
        <div className={styles.cardHeader}>
          <div>
            <h2 className={styles.cardTitle}>{t("MonitoringTab.historyTitle")}</h2>
            <p className={styles.cardDesc}>{t("MonitoringTab.dataPointsCount", { count: chartData.length })}</p>
          </div>
          <SegmentedControl
            options={CHART_TABS.map((ct) => ({
              value: ct.key,
              label: ct.labelKey ? t(ct.labelKey) : ct.label,
            }))}
            value={chartTab}
            onChange={setChartTab}
            ariaLabel={t("MonitoringTab.chartTabsAria")}
          />
        </div>
        <div className={styles.cardBody}>
          {rrdError ? (
            <ErrorState onRetry={retryRrd} />
          ) : (
            <>
              {chartTab === "cpu" && (
                <RrdChart
                  data={chartData}
                  series={[{ key: "cpu", label: t("MonitoringTab.seriesCpu"), color: "--color-info" }]}
                  unit="%"
                  height={260}
                />
              )}
              {chartTab === "memory" && (
                <RrdChart
                  data={chartData}
                  series={[{ key: "memory", label: t("MonitoringTab.seriesMemory"), color: "--color-success" }]}
                  unit="%"
                  height={260}
                />
              )}
              {chartTab === "network" && (
                <RrdChart
                  data={netChartData}
                  series={[
                    { key: "netin",  label: t("MonitoringTab.seriesDownload"), color: "--color-info" },
                    { key: "netout", label: t("MonitoringTab.seriesUpload"), color: "--color-danger" },
                  ]}
                  unit={netUnit}
                  height={260}
                  yAxisWidth={64}
                />
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
