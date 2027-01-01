/**
 * RrdChart.jsx
 * recharts AreaChart 包裝，供資源監控頁、資源詳情監控分頁、AI API 用量頁共用。
 *
 * Props:
 *   - data:   [{ time: "14:05", <seriesKey>: number|null, ... }]
 *   - series: [{ key, label, color }] — color 可傳 "--css-var" 名稱（以 var() 交給瀏覽器解析主題色）或色碼
 *   - unit:   y 軸與 tooltip 的單位字串（如 "%"）
 *   - height: 圖高，預設 200
 *   - title:  圖表上方小標（選填）
 *   - legend: 在小標那一列畫圖例（色點＋名稱）。同一張圖有兩條以上的線時要開：
 *             觸控裝置沒有滑過，不畫圖例就分不出哪條線是什麼
 *   - connectNulls: 缺值處要不要連起來，預設 false。缺值代表關機或離線期間沒有資料，
 *             預設斷開才看得出缺口；只有確實想略過缺點時才傳 true
 *   - formatTick／formatValue: y 軸刻度與 tooltip 數值的寫法（選填）。預設是「數值＋unit」、
 *             tooltip 帶兩位小數（給百分比用）；次數、Tokens 這類整數要自己給，例如 45K、125,405
 *   - niceScale: y 軸改用整數刻度（見 niceScale.js），給沒有天然上限的數值；預設是「最大值 × 1.3」
 *   - yAxisWidth: y 軸刻度文字預留的寬度（px），預設 48。刻度文字較長時（如「2.25MB/s」）
 *             要傳更大的值，否則左邊會被 svg 裁掉
 */

import { useId } from "react";
import { useTranslation } from "react-i18next";
import { useTheme } from "../../contexts/ThemeContext";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import styles from "./RrdChart.module.scss";
import { niceTicks } from "./niceScale";

/* 主題色一律寫 var() 交給瀏覽器在繪製時解析：body.dark 與主色樣式都是 ThemeProvider
   的 effect 切換的，在 render 讀 getComputedStyle 會讀到舊主題，React Compiler
   也會把沒有反應式依賴的讀取快取住。var() 的備援色只在變數未定義時才用 */
function cssColor(color) {
  if (typeof color === "string" && color.startsWith("--")) {
    return `var(${color}, #2b4d98)`;
  }
  return color ?? "#2b4d98";
}

export default function RrdChart({
  data,
  series,
  unit = "",
  height = 200,
  title,
  legend = false,
  connectNulls = false,
  formatTick,
  formatValue,
  niceScale = false,
  yAxisWidth = 48,
}) {
  const { t } = useTranslation("components");
  /* 只訂閱不讀值：明暗或主色變動時重繪一次，顏色本身由 var() 在繪製時解析 */
  useTheme();
  // useId 可能含冒號等非法字元，清掉才能安全用於 SVG url(#...)
  const gradientId = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const axisColor = cssColor("--color-text-muted");
  const gridColor = cssColor("--color-border");

  const tooltipStyle = {
    borderRadius: 8,
    border: `1px solid ${gridColor}`,
    background: cssColor("--color-surface"),
    color: cssColor("--color-text"),
    fontSize: 12,
  };

  const hasData = Boolean(data && data.length > 0);
  /* 整數刻度：各條線的最大值決定上限，刻度等距 */
  const ticks = niceScale && hasData
    ? niceTicks(Math.max(0, ...data.flatMap((point) => series.map((s) => Number(point[s.key]) || 0))))
    : null;
  const tickText = formatTick ?? ((value) => `${value}${unit}`);
  const valueText = formatValue ?? ((value) => `${Number(value).toFixed(2)}${unit}`);

  return (
    <div className={styles.chart}>
      {(title || (legend && hasData)) && (
        <div className={styles.chartHead}>
          {title && <p className={styles.chartTitle}>{title}</p>}
          {legend && hasData && (
            <ul className={styles.legend}>
              {series.map((s) => (
                <li key={s.key}>
                  <i style={{ background: cssColor(s.color) }} aria-hidden="true" />
                  {s.label}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {!data || data.length === 0 ? (
        <div className={styles.empty} style={{ height }}>
          {t("RrdChart.noTrendData")}
        </div>
      ) : (
        <ResponsiveContainer width="100%" height={height}>
          <AreaChart data={data} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
            <defs>
              {series.map((s) => (
                <linearGradient
                  key={s.key}
                  id={`${gradientId}-${s.key}`}
                  x1="0"
                  y1="0"
                  x2="0"
                  y2="1"
                >
                  <stop offset="5%" stopColor={cssColor(s.color)} style={{ stopColor: cssColor(s.color) }} stopOpacity={0.3} />
                  <stop offset="95%" stopColor={cssColor(s.color)} style={{ stopColor: cssColor(s.color) }} stopOpacity={0} />
                </linearGradient>
              ))}
            </defs>
            <CartesianGrid strokeDasharray="3 3" stroke={gridColor} style={{ stroke: gridColor }} vertical={false} />
            <XAxis
              dataKey="time"
              tick={{ fontSize: 11, fill: axisColor, style: { fill: axisColor } }}
              axisLine={false}
              tickLine={false}
            />
            <YAxis
              domain={ticks ? [0, ticks[ticks.length - 1]] : [0, (max) => Math.max(Math.ceil(max * 1.3), 1)]}
              ticks={ticks ?? undefined}
              tickFormatter={tickText}
              tick={{ fontSize: 11, fill: axisColor, style: { fill: axisColor } }}
              axisLine={false}
              tickLine={false}
              width={yAxisWidth}
            />
            <Tooltip
              contentStyle={tooltipStyle}
              formatter={(value, name) => [valueText(value), name]}
              cursor={{ stroke: gridColor, strokeDasharray: "4 4", style: { stroke: gridColor } }}
            />
            {series.map((s) => (
              <Area
                key={s.key}
                type="monotone"
                dataKey={s.key}
                name={s.label}
                stroke={cssColor(s.color)}
                strokeWidth={2}
                fill={`url(#${gradientId}-${s.key})`}
                dot={false}
                activeDot={{ r: 4 }}
                connectNulls={connectNulls}
              />
            ))}
          </AreaChart>
        </ResponsiveContainer>
      )}
    </div>
  );
}
