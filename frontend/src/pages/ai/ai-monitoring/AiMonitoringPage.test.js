import { describe, expect, test } from "vitest";
import { buildAttentionItems, fillTrendSeriesGaps, mergeModelRows } from "./AiMonitoringPage";
import {
  formatDuration,
  formatModelDisplay,
  formatTokenRate,
  formatTokens,
  formatTokensAxis,
  isOkStatus,
  presetToBucket,
  usageEvidence,
} from "../aiFormat";

const t = (key, values = {}) => `${key}:${JSON.stringify(values)}`;

describe("AiMonitoringPage formatting", () => {
  test("長區間使用日 bucket，短區間使用小時 bucket", () => {
    expect(presetToBucket("7d")).toBe("hour");
    expect(presetToBucket("30d")).toBe("day");
    expect(presetToBucket("90d")).toBe("day");
  });

  test("監控數字以可讀單位呈現", () => {
    expect(formatTokens(1200)).toBe("1.2K");
    expect(formatTokens(1200000)).toBe("1.2M");
    expect(formatDuration(1200)).toBe("1.2s");
    expect(formatDuration(null)).toBe("—");
    expect(formatTokenRate(12.345)).toBe("12.35 tok/s");
    expect(formatTokenRate(null)).toBe("—");
  });

  test("模型名稱保留公開可辨識部分", () => {
    expect(formatModelDisplay("models--Qwen--Qwen2.5-7B")).toBe("Qwen/Qwen2.5-7B");
    expect(formatModelDisplay("/home/hmr0836/models/gemma4-26b-a4b-it-fp8")).toBe("gemma4-26b-a4b-it-fp8");
    expect(formatModelDisplay("public-model")).toBe("public-model");
  });

  test("呼叫狀態只把明確成功值視為成功", () => {
    expect(isOkStatus("success")).toBe(true);
    expect(isOkStatus(200)).toBe(true);
    expect(isOkStatus("upstream_http_503")).toBe(false);
  });

  test("Token 證據：成功看用量回報，失敗顯示 log 錯誤代碼", () => {
    const evidence = (status, error_message, usage_reported = false) => usageEvidence({ status, error_message, usage_reported });
    expect(evidence("success", null, true)).toBe("success");
    expect(evidence("success", null, false)).toBeNull();
    /* 失敗列即使已回報用量也不標 success */
    expect(evidence("error", "generation_timeout", true)).toBe("timeout");
    expect(evidence("error", "upstream_http_429")).toBe("429 rate_limit");
    expect(evidence("error", "upstream_http_404")).toBe("HTTP 404");
    expect(evidence("error", "upstream_http_502")).toBe("HTTP 502");
    expect(evidence("error", "queue_timeout")).toBe("server_busy");
    expect(evidence("error", "queue_full")).toBe("server_busy");
    expect(evidence("error", "request_timeout")).toBe("timeout");
    expect(evidence("error", "upstream_unavailable")).toBe("upstream_unavailable");
    expect(evidence("error", "incomplete_stream")).toBe("incomplete_stream");
    expect(evidence("cancelled", "client_disconnected")).toBe("cancelled");
    expect(evidence("error", "Connection reset by peer")).toBe("error");
    expect(evidence("error", null)).toBe("error");
  });
});

describe("AiMonitoringPage attention rules", () => {
  test("does not create an alert when services and usage are healthy", () => {
    const items = buildAttentionItems({
      overview: { summary: { error_rate: 1.2 }, comparison: { error_rate_delta: -0.4 } },
      runtime: {
        gateway: { status: "available", readiness: true },
        summary: { offline: 0, degraded: 0 },
      },
      overviewError: null,
      runtimeError: null,
    }, t);

    expect(items).toEqual([]);
  });

  test("centralizes gateway, model, and error-rate problems", () => {
    const items = buildAttentionItems({
      overview: {
        summary: { error_rate: 12.3, failed_calls: 9 },
        comparison: { error_rate_delta: 2.1 },
      },
      runtime: {
        gateway: { status: "degraded", readiness: false },
        summary: { offline: 1, degraded: 2 },
      },
      overviewError: null,
      runtimeError: null,
    }, t);

    expect(items.map((item) => item.key)).toEqual(["gateway", "models", "errors"]);
    expect(items.map((item) => item.target)).toEqual(["runtime", "models", "api-errors"]);
    expect(items.every((item) => item.tone === "critical")).toBe(true);
  });

  test("reports failed overview and runtime requests", () => {
    const items = buildAttentionItems({
      overview: null,
      runtime: null,
      overviewError: new Error("overview"),
      runtimeError: new Error("runtime"),
    }, t);

    expect(items.map((item) => item.key)).toEqual(["usage", "gateway"]);
  });
});

describe("AiMonitoringPage model details", () => {
  test("merges usage and runtime models using their public display name", () => {
    const rows = mergeModelRows(
      [{
        model_name: "/models/gemma4-26b",
        total_calls: 12,
        total_tokens: 3400,
        failed_calls: 1,
        error_rate: 8.3,
        avg_latency_ms: 900,
      }],
      [{
        name: "gemma4-26b",
        status: "degraded",
        healthy_deployments: 2,
        unhealthy_deployments: 1,
      }],
    );

    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      model_name: "/models/gemma4-26b",
      total_calls: 12,
      runtime_status: "degraded",
      healthy_deployments: 2,
      unhealthy_deployments: 1,
    });
  });

  test("keeps every usage row when raw names share a display name", () => {
    const rows = mergeModelRows(
      [
        { model_name: "/models/gemma4-26b", total_calls: 12, total_tokens: 3400, failed_calls: 1 },
        { model_name: "Gemma4-26b", total_calls: 3, total_tokens: 90, failed_calls: 3 },
      ],
      [{ name: "gemma4-26b", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
    );

    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatchObject({ model_name: "/models/gemma4-26b", total_calls: 12, runtime_status: "online" });
    expect(rows[1]).toMatchObject({ model_name: "Gemma4-26b", total_calls: 3, failed_calls: 3 });
  });

  test("保留總覽的逐來源呼叫次數，合併執行狀態時不遺失", () => {
    const rows = mergeModelRows(
      [{ model_name: "rare", total_calls: 30, total_tokens: 300, failed_calls: 0, proxy_calls: 0, template_calls: 30 }],
      [{ name: "rare", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
    );

    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ proxy_calls: 0, template_calls: 30, runtime_status: "online" });
  });

  test("keeps runtime-only models visible", () => {
    const rows = mergeModelRows([], [{ name: "unused-model", status: "online" }]);

    expect(rows).toEqual([expect.objectContaining({
      model_name: "unused-model",
      total_calls: 0,
      runtime_status: "online",
    })]);
  });

  test("總覽還沒成功時用量未知：只出現在執行狀態的模型填 null，不是 0", () => {
    const rows = mergeModelRows(undefined, [{ name: "unknown-usage", status: "online" }], false);

    expect(rows).toHaveLength(1);
    expect(rows[0].total_calls).toBeNull();
    expect(rows[0].total_tokens).toBeNull();
    expect(rows[0].failed_calls).toBeNull();
  });

  test("總覽成功但清單裡沒有這個模型才是真的沒被呼叫，填 0", () => {
    const rows = mergeModelRows([], [{ name: "unused-model", status: "online" }], true);

    expect(rows[0].total_calls).toBe(0);
    expect(rows[0].total_tokens).toBe(0);
  });

  test("/health 探測失敗時部署數填 null，不是 0", () => {
    const rows = mergeModelRows(
      [{ model_name: "gemma4-26b", total_calls: 12, total_tokens: 3400, failed_calls: 1 }],
      [{ name: "gemma4-26b", status: "unknown", healthy_deployments: 0, unhealthy_deployments: 0 }],
      true,
      false,
    );

    expect(rows[0].healthy_deployments).toBeNull();
    expect(rows[0].unhealthy_deployments).toBeNull();
  });

  test("用量未知的模型排序時當 0，不會排到有用量前面", () => {
    const rows = mergeModelRows(
      [{ model_name: "used-model", total_calls: 2, total_tokens: 10, failed_calls: 0 }],
      [
        { name: "used-model", status: "online" },
        { name: "unknown-usage", status: "online" },
      ],
      false,
    );

    expect(rows.map((row) => row.model_name)).toEqual(["used-model", "unknown-usage"]);
  });
});

describe("AiMonitoringPage 趨勢補零", () => {
  const point = (bucket_start, total_calls) => ({
    bucket_start,
    total_calls,
    successful_calls: total_calls,
    failed_calls: 0,
    total_tokens: total_calls * 10,
    error_rate: 0,
    avg_latency_ms: 100,
    proxy_calls: total_calls,
    template_calls: 0,
  });

  test("小時 bucket：中間沒有呼叫的時段補 0，錯誤率與延遲為 null", () => {
    const filled = fillTrendSeriesGaps([
      point("2026-12-17T09:00:00Z", 5),
      point("2026-12-17T12:00:00Z", 3),
    ], "hour");

    expect(filled.map((row) => row.bucket_start)).toEqual([
      "2026-12-17T09:00:00Z",
      "2026-12-17T10:00:00.000Z",
      "2026-12-17T11:00:00.000Z",
      "2026-12-17T12:00:00Z",
    ]);
    expect(filled[1]).toMatchObject({ total_calls: 0, failed_calls: 0, total_tokens: 0, error_rate: null, avg_latency_ms: null });
    expect(filled[3].total_calls).toBe(3);
  });

  test("有起訖時首尾的空檔也補：第一筆呼叫在區間中段時，前面也看得到 0", () => {
    /* day bucket 是當地午夜：以 UTC 為時區時就是 00:00Z */
    const filled = fillTrendSeriesGaps(
      [point("2026-12-17T00:00:00Z", 2)],
      "day",
      "2026-12-15T08:00:00Z",
      "2026-12-18T12:00:00Z",
      "UTC",
    );

    expect(filled.map((row) => row.bucket_start)).toEqual([
      "2026-12-15T00:00:00.000Z",
      "2026-12-16T00:00:00.000Z",
      "2026-12-17T00:00:00Z",
      "2026-12-18T00:00:00.000Z",
    ]);
    expect(filled[0].total_calls).toBe(0);
    expect(filled[2].total_calls).toBe(2);
  });

  test("day bucket 跨夏令時間切換時，當地午夜位移一小時的真實資料仍對得上格子", () => {
    /* America/New_York 在 2026-11-01 從夏令時間轉為標準時間：午夜由 04:00Z 變成 05:00Z */
    const rows = [
      "2026-10-30T04:00:00Z",
      "2026-10-31T04:00:00Z",
      "2026-11-01T04:00:00Z",
      "2026-11-02T05:00:00Z",
      "2026-11-03T05:00:00Z",
    ].map((bucket_start) => point(bucket_start, 10));
    const filled = fillTrendSeriesGaps(
      rows,
      "day",
      "2026-10-28T12:00:00Z",
      "2026-11-03T12:00:00Z",
      "America/New_York",
    );

    expect(filled.map((row) => row.total_calls)).toEqual([0, 0, 10, 10, 10, 10, 10]);
    expect(filled.filter((row) => row.total_calls === 10)).toHaveLength(5);
    expect(filled.map((row) => row.bucket_start)).toContain("2026-11-02T05:00:00Z");
    expect(filled.map((row) => row.bucket_start)).toContain("2026-11-03T05:00:00Z");
  });

  test("對不到小時格的真實資料併入依時間排序，不可丟掉", () => {
    const filled = fillTrendSeriesGaps([
      point("2026-12-17T09:00:00Z", 5),
      point("2026-12-17T09:30:00Z", 7),
      point("2026-12-17T12:00:00Z", 3),
    ], "hour");

    expect(filled.map((row) => row.total_calls)).toEqual([5, 7, 0, 0, 3]);
    expect(filled.map((row) => row.bucket_start)).toEqual([
      "2026-12-17T09:00:00Z",
      "2026-12-17T09:30:00Z",
      "2026-12-17T10:00:00.000Z",
      "2026-12-17T11:00:00.000Z",
      "2026-12-17T12:00:00Z",
    ]);
  });

  test("沒有資料或起訖時只補最早與最晚一筆之間", () => {
    expect(fillTrendSeriesGaps([], "hour")).toEqual([]);
    expect(fillTrendSeriesGaps(null, "hour")).toEqual([]);
    expect(fillTrendSeriesGaps([point("2026-12-17T09:00:00Z", 1)], "hour")).toHaveLength(1);
  });
});

describe("AiMonitoringPage 圖表 Y 軸刻度", () => {
  test("Tokens 刻度不帶一位小數，600K 不會被裁成 600.0K", () => {
    expect(formatTokensAxis(600_000)).toBe("600K");
    expect(formatTokensAxis(450_000)).toBe("450K");
    expect(formatTokensAxis(1_500)).toBe("1.5K");
    expect(formatTokensAxis(1_200_000)).toBe("1.2M");
    expect(formatTokensAxis(999)).toBe("999");
    expect(formatTokensAxis(10_000)).toBe("10K");
  });
});
