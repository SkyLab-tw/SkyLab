// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import RrdChart from "./RrdChart";

const themeState = vi.hoisted(() => ({ theme: "light" }));

vi.mock("../../contexts/ThemeContext", () => ({
  useTheme: () => ({ theme: themeState.theme, primaryColor: "#2b4d98" }),
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

/* 只驗證 RrdChart 傳給 recharts 的 props：顏色要用 var()、缺值預設斷開。
   recharts 本體的繪圖行為不在這裡測，替身把收到的 props 寫成 data 屬性 */
vi.mock("recharts", () => ({
  Area: (props) => (
    <div
      data-testid={`area-${props.dataKey}`}
      data-connect-nulls={String(props.connectNulls)}
      data-stroke={props.stroke}
      data-stroke-style={props.style?.stroke ?? ""}
    />
  ),
  AreaChart: ({ children, data }) => (
    <div data-testid="area-chart" data-points={JSON.stringify(data)}>
      {children}
    </div>
  ),
  CartesianGrid: (props) => (
    <div
      data-testid="grid"
      data-stroke={props.stroke}
      data-stroke-style={props.style?.stroke ?? ""}
    />
  ),
  ResponsiveContainer: ({ children }) => <>{children}</>,
  Tooltip: (props) => (
    <div
      data-testid="tooltip"
      data-cursor-stroke={props.cursor?.stroke ?? ""}
      data-background={props.contentStyle?.background ?? ""}
      data-color={props.contentStyle?.color ?? ""}
      data-border={props.contentStyle?.border ?? ""}
    />
  ),
  XAxis: (props) => (
    <div
      data-testid="x-axis"
      data-fill={props.tick?.fill ?? ""}
      data-fill-style={props.tick?.style?.fill ?? ""}
    />
  ),
  YAxis: (props) => (
    <div
      data-testid="y-axis"
      data-fill={props.tick?.fill ?? ""}
      data-fill-style={props.tick?.style?.fill ?? ""}
      data-width={props.width}
    />
  ),
}));

const DATA = [
  { time: "02:00", cpu: 40 },
  { time: "03:00", cpu: null },
  { time: "08:00", cpu: 42 },
];
const SERIES = [{ key: "cpu", label: "CPU %", color: "--color-info" }];

let host, root;

async function render(props) {
  await act(async () => {
    root.render(<RrdChart data={DATA} series={SERIES} unit="%" {...props} />);
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  themeState.theme = "light";
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("RrdChart 主題色", () => {
  test("顏色一律用 var() 傳給 recharts，render 不讀 getComputedStyle", async () => {
    const getComputedStyleSpy = vi.spyOn(window, "getComputedStyle");
    try {
      await render({ legend: true });
    } finally {
      getComputedStyleSpy.mockRestore();
    }
    expect(getComputedStyleSpy).not.toHaveBeenCalledWith(document.body);

    const area = host.querySelector('[data-testid="area-cpu"]');
    expect(area.dataset.stroke).toBe("var(--color-info, #2b4d98)");
    expect(host.querySelector('[data-testid="grid"]').dataset.stroke).toBe(
      "var(--color-border, #2b4d98)",
    );
    expect(host.querySelector('[data-testid="x-axis"]').dataset.fill).toBe(
      "var(--color-text-muted, #2b4d98)",
    );
    expect(host.querySelector('[data-testid="x-axis"]').dataset.fillStyle).toBe(
      "var(--color-text-muted, #2b4d98)",
    );
    const tooltip = host.querySelector('[data-testid="tooltip"]');
    expect(tooltip.dataset.background).toBe("var(--color-surface, #2b4d98)");
    expect(tooltip.dataset.color).toBe("var(--color-text, #2b4d98)");
    expect(tooltip.dataset.border).toBe("1px solid var(--color-border, #2b4d98)");
    expect(tooltip.dataset.cursorStroke).toBe("var(--color-border, #2b4d98)");

    const stops = host.querySelectorAll("stop");
    expect(stops).toHaveLength(2);
    for (const stop of stops) {
      expect(stop.getAttribute("stop-color")).toBe("var(--color-info, #2b4d98)");
    }
    const legendDot = host.querySelector(".legend i, ul li i");
    expect(legendDot?.style.background).toContain("var(--color-info");
  });

  test("色碼原樣傳遞，不包成 var()", async () => {
    await render({ series: [{ key: "cpu", label: "CPU %", color: "#123456" }] });
    expect(host.querySelector('[data-testid="area-cpu"]').dataset.stroke).toBe("#123456");
  });

  test("主題變動時元件會跟著重繪，顏色仍是 var() 而不是舊主題的解析值", async () => {
    await render();
    themeState.theme = "dark";
    await render();
    expect(host.querySelector('[data-testid="area-cpu"]').dataset.stroke).toBe(
      "var(--color-info, #2b4d98)",
    );
  });
});

describe("RrdChart yAxisWidth", () => {
  test("沒傳 yAxisWidth 時 Y 軸寬度預設 48", async () => {
    await render();
    expect(host.querySelector('[data-testid="y-axis"]').dataset.width).toBe("48");
  });

  test("傳 yAxisWidth 時會傳給 YAxis 的 width", async () => {
    await render({ yAxisWidth: 64 });
    expect(host.querySelector('[data-testid="y-axis"]').dataset.width).toBe("64");
  });
});

describe("RrdChart 缺值", () => {
  test("預設不連接缺值，缺點原樣交給圖表斷開", async () => {
    await render();
    expect(host.querySelector('[data-testid="area-cpu"]').dataset.connectNulls).toBe("false");
    const points = JSON.parse(host.querySelector('[data-testid="area-chart"]').dataset.points);
    expect(points[1].cpu).toBeNull();
  });

  test("明確傳 connectNulls 才連起來", async () => {
    await render({ connectNulls: true });
    expect(host.querySelector('[data-testid="area-cpu"]').dataset.connectNulls).toBe("true");
  });
});
