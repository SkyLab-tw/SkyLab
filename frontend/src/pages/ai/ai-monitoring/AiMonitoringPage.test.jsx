// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import AiMonitoringPage from "./AiMonitoringPage";

const mocks = vi.hoisted(() => ({
  overview: vi.fn(),
  runtime: vi.fn(),
  listProxyCalls: vi.fn(),
  listTemplateCalls: vi.fn(),
  listUsersUsage: vi.fn(),
  exportCsv: vi.fn(),
  downloadBlob: vi.fn(),
  createGrafanaSession: vi.fn(),
  t: (key) => key,
  toast: { error: vi.fn(), success: vi.fn() },
}));

vi.mock("../../../services/aiMonitoring", () => ({
  AiMonitoringService: {
    overview: mocks.overview,
    runtime: mocks.runtime,
    listProxyCalls: mocks.listProxyCalls,
    listTemplateCalls: mocks.listTemplateCalls,
    listUsersUsage: mocks.listUsersUsage,
    exportCsv: mocks.exportCsv,
  },
}));
vi.mock("../../../services/api", () => ({ downloadBlob: mocks.downloadBlob }));
vi.mock("../../../services/monitoring", () => ({
  MonitoringService: { createGrafanaSession: mocks.createGrafanaSession },
}));
vi.mock("../../../i18n", () => ({ default: { language: "en" } }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({
  default: ({ options = [], value, onChange, ariaLabel }) => (
    <div data-group={ariaLabel}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          data-value={option.value}
          aria-pressed={option.value === value}
          onClick={() => onChange(option.value)}
        >
          {option.label}
          {option.badge != null ? <span>{option.badge}</span> : null}
        </button>
      ))}
    </div>
  ),
}));

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function overviewWith(totalCalls) {
  return {
    summary: { total_calls: totalCalls, total_tokens: 0, error_rate: 0, failed_calls: 0 },
    series: [],
    model_breakdown: [],
  };
}

let root;
let host;

/* 明細分頁是共用 Tabs（role="tab"，導覽錨點 data-guide-tab="ai-monitoring-<value>"） */
const detailTab = (value) => host.querySelector(`[role="tab"][data-guide-tab="ai-monitoring-${value}"]`);

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick 再等 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<AiMonitoringPage />)); });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.runtime.mockResolvedValue({ gateway: { status: "available", readiness: true }, models: [], summary: {} });
  mocks.listProxyCalls.mockResolvedValue({ data: [], count: 0 });
  mocks.listTemplateCalls.mockResolvedValue({ data: [], count: 0 });
  mocks.listUsersUsage.mockResolvedValue({ data: [], count: 0 });
  mocks.createGrafanaSession.mockResolvedValue({ enabled: false });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("AiMonitoringPage", () => {
  test("a slow response for the previous range does not overwrite the new range", async () => {
    const first = deferred();
    const second = deferred();
    mocks.overview
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    await renderPage();
    await flush();
    const ninety = host.querySelector('[data-group="AiMonitoringPage.rangeLabel"] [data-value="90d"]');
    await act(async () => { ninety.click(); });
    await flush();
    expect(mocks.overview).toHaveBeenCalledTimes(2);
    // 起訖在抓取時才算，key 只放區間代號；執行狀態與區間無關，換區間不重抓
    expect(mocks.overview.mock.calls[1][0]).toEqual({
      startDate: expect.any(String), endDate: expect.any(String), bucket: "day", compare: true, source: "all",
    });
    expect(mocks.runtime).toHaveBeenCalledTimes(1);

    await act(async () => { second.resolve(overviewWith(9090)); });
    await flush();
    await act(async () => { first.resolve(overviewWith(7777)); });
    await flush();

    expect(host.textContent).toContain("9,090");
    expect(host.textContent).not.toContain("7,777");
  });

  test("AI Gateway readiness alert opens the models tab on this page", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.runtime.mockRejectedValue(new Error("gateway down"));

    await renderPage();
    await flush();

    const proxyTab = detailTab("proxy");
    await act(async () => { proxyTab.click(); });
    expect(proxyTab.getAttribute("aria-selected")).toBe("true");

    const alertRow = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("AiMonitoringPage.attentionGatewayTitle"));
    expect(alertRow).toBeTruthy();
    await act(async () => { alertRow.click(); });

    expect(detailTab("models").getAttribute("aria-selected")).toBe("true");
  });

  const buttonNamed = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

  test("明細一筆都還沒拿到就失敗：顯示錯誤＋重試、分頁數字是「—」，不會說成「沒有資料」", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.listProxyCalls.mockRejectedValue(new Error("down"));

    await renderPage();
    await flush();
    expect(detailTab("proxy").textContent).toContain("—");
    await act(async () => { detailTab("proxy").click(); });

    expect(host.textContent).toContain("Error.title");
    expect(host.textContent).not.toContain("AiMonitoringPage.emptyCallsTitle");

    mocks.listProxyCalls.mockResolvedValue({ data: [], count: 0 });
    await act(async () => { buttonNamed("Error.retry").click(); });
    await flush();

    expect(host.textContent).toContain("AiMonitoringPage.emptyCallsTitle");
    expect(detailTab("proxy").textContent).not.toContain("—");
  });

  test("模型分頁：總覽失敗但執行狀態有模型時照常列出；兩份都沒列才顯示錯誤", async () => {
    mocks.overview.mockRejectedValue(new Error("usage down"));
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "Qwen/Qwen2.5-7B", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
      summary: {},
    });

    await renderPage();
    await flush();
    expect(host.querySelector("table")).toBeTruthy();
    expect(host.textContent).not.toContain("Error.title");

    act(() => root.unmount());
    root = createRoot(host);
    mocks.runtime.mockResolvedValue({ gateway: { status: "available", readiness: true }, models: [], summary: {} });
    await renderPage();
    await flush();

    expect(host.textContent).toContain("Error.title");
    expect(host.textContent).not.toContain("AiMonitoringPage.emptyModelBreakdown");
    expect(detailTab("models").textContent).toContain("—");
  });

  test("模型分頁：總覽失敗時用量顯示「—」而不是 0，模型名稱不可點進呼叫紀錄", async () => {
    mocks.overview.mockRejectedValue(new Error("usage down"));
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "Qwen/Qwen2.5-7B", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
      summary: {},
    });

    await renderPage();
    await flush();

    const row = host.querySelector("tbody tr");
    expect(row).toBeTruthy();
    expect(row.children[0].textContent).toContain("Qwen2.5-7B");
    expect(row.children[0].querySelector("button")).toBeNull();
    /* 呼叫次數、Tokens 總計都是未知，不是確定的 0 */
    expect(row.children[3].textContent).toBe("—");
    expect(row.children[4].textContent).toBe("—");
  });

  test("範本呼叫的搜尋可比對 preset", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.listTemplateCalls.mockResolvedValue({
      data: [{
        id: 7,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "presetcall1",
        user_full_name: "王小明",
        user_email: "a@campus.edu.tw",
        model_name: "Qwen/Qwen2.5-7B",
        call_type: "template_recommendation",
        preset: "weekly_report",
        input_tokens: 100,
        output_tokens: 50,
        request_duration_ms: 800,
        first_token_ms: 200,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      }],
      count: 1,
    });

    await renderPage();
    await flush();
    await act(async () => { detailTab("template").click(); });
    await flush();

    const input = host.querySelector('input[aria-label="AiMonitoringPage.searchPlaceholderCalls"]');
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    const type = async (value) => {
      await act(async () => {
        setValue.call(input, value);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    };

    await type("weekly_report");
    expect(host.querySelector("tbody tr")).toBeTruthy();

    await type("no-such-preset");
    expect(host.querySelector("tbody tr")).toBeNull();
    expect(host.textContent).toContain("AiMonitoringPage.emptyCallsTitle");
  });

  test("狀態篩選與模型下鑽帶進查詢參數交給後端，不只在最新 100 筆裡找", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(12),
      model_breakdown: [{ model_name: "Qwen/Qwen2.5-7B", total_calls: 12, total_tokens: 3400, failed_calls: 1, error_rate: 8.3, avg_latency_ms: 900 }],
    });
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "Qwen/Qwen2.5-7B", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
      summary: {},
    });

    await renderPage();
    await flush();
    expect(mocks.listProxyCalls.mock.calls[0][0]).not.toHaveProperty("status");
    expect(mocks.listProxyCalls.mock.calls[0][0]).not.toHaveProperty("modelName");

    /* 從模型表點進來：模型名稱交給後端 model_name 篩選 */
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Qwen/Qwen2.5-7B"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();
    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).toMatchObject({ modelName: "Qwen/Qwen2.5-7B" });
    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).not.toHaveProperty("status");

    /* 狀態篩選：切到「失敗」時查詢帶 failed（error 與 cancelled 都是失敗），不是只送 error */
    const errorFilter = host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]');
    await act(async () => { errorFilter.click(); });
    await flush();
    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).toMatchObject({ status: "failed" });
  });

  test("點錯誤率告警時清掉模型下鑽，查詢不再帶上一個模型的 modelName", async () => {
    mocks.overview.mockResolvedValue({
      summary: { total_calls: 10, total_tokens: 0, error_rate: 12, failed_calls: 2 },
      comparison: { error_rate_delta: 1.5 },
      series: [],
      model_breakdown: [{ model_name: "m1", total_calls: 10, total_tokens: 100, failed_calls: 2, error_rate: 20, avg_latency_ms: 100 }],
    });
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "m1", status: "online", healthy_deployments: 1, unhealthy_deployments: 0 }],
      summary: {},
    });
    mocks.listProxyCalls.mockResolvedValue({
      data: [{
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "m1call1",
        user_email: "a@campus.edu.tw",
        model_name: "m1",
        request_type: "chat_completion",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      }],
      count: 1,
    });

    await renderPage();
    await flush();
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("m1"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();
    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).toMatchObject({ modelName: "m1" });

    const alertRow = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("AiMonitoringPage.attentionErrorRateTitle"));
    expect(alertRow).toBeTruthy();
    await act(async () => { alertRow.click(); });
    await flush();

    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).toMatchObject({ status: "failed" });
    expect(mocks.listProxyCalls.mock.calls.at(-1)[0]).not.toHaveProperty("modelName");
  });

  test("換篩選回應還沒到時顯示載入中，不先露出上一個篩選的清單", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    const successRow = {
      id: 1,
      created_at: "2026-11-17T06:30:00Z",
      request_id: "okcall1",
      user_full_name: "王小明",
      user_email: "ok@campus.edu.tw",
      model_name: "Qwen/Qwen2.5-7B",
      request_type: "chat_completion",
      input_tokens: 10,
      output_tokens: 5,
      request_duration_ms: 100,
      first_token_ms: 10,
      e2e_output_tokens_per_second: 10,
      usage_reported: true,
      status: "success",
    };
    const pending = deferred();
    mocks.listProxyCalls.mockImplementation((params) => (
      params?.status || params?.modelName ? pending.promise : Promise.resolve({ data: [successRow], count: 1 })
    ));

    await renderPage();
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    await flush();
    expect(host.textContent).toContain("ok@campus.edu.tw");

    const errorFilter = host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]');
    await act(async () => { errorFilter.click(); });
    await flush();

    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
    expect(host.textContent).not.toContain("ok@campus.edu.tw");
    expect(host.textContent).not.toContain("AiMonitoringPage.emptyCallsTitle");
    expect(detailTab("proxy").textContent).toContain("—");
  });

  test("金鑰 API 換到「失敗」篩選第一次就失敗後，背景重抓不把錯誤畫面閃回載入中", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<AiMonitoringPage />, client)); });
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    await flush();

    mocks.listProxyCalls.mockRejectedValue(new Error("down"));
    const errorFilter = host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]');
    await act(async () => { errorFilter.click(); });
    await flush();
    expect(host.textContent).toContain("Error.retry");

    const pending = deferred();
    mocks.listProxyCalls.mockReturnValue(pending.promise);
    act(() => { void client.refetchQueries({ queryKey: ["aiMonitoring"] }); });
    await flush();
    await flush();

    expect(host.textContent).toContain("Error.retry");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();

    /* 按重試才回到載入中，不顯示舊篩選的清單 */
    await act(async () => { buttonNamed("Error.retry").click(); });
    await flush();
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
    expect(host.textContent).not.toContain("Error.retry");
  });

  test("範本模型下鑽第一次就失敗後，背景重抓不把錯誤畫面閃回載入中", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(5),
      model_breakdown: [{ model_name: "template-only-model", total_calls: 5, total_tokens: 100, failed_calls: 0, error_rate: 0, avg_latency_ms: 100, proxy_calls: 0, template_calls: 5 }],
    });
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<AiMonitoringPage />, client)); });
    await flush();

    mocks.listTemplateCalls.mockImplementation((params) => (
      params?.modelName ? Promise.reject(new Error("down")) : Promise.resolve({ data: [], count: 0 })
    ));
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("template-only-model"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();
    expect(detailTab("template").getAttribute("aria-selected")).toBe("true");
    expect(mocks.listTemplateCalls.mock.calls.at(-1)[0]).toMatchObject({ modelName: "template-only-model" });
    expect(host.textContent).toContain("Error.retry");

    const pending = deferred();
    mocks.listTemplateCalls.mockReturnValue(pending.promise);
    act(() => { void client.refetchQueries({ queryKey: ["aiMonitoring"] }); });
    await flush();
    await flush();

    expect(host.textContent).toContain("Error.retry");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();

    /* 按重試才回到載入中，不顯示舊篩選的清單 */
    await act(async () => { buttonNamed("Error.retry").click(); });
    await flush();
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
    expect(host.textContent).not.toContain("Error.retry");
  });

  test("搜尋框有字時可按 ✕ 清掉", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    await renderPage();
    await flush();

    const input = host.querySelector('input[aria-label="AiMonitoringPage.searchPlaceholderModels"]');
    expect(buttonNamed("close")).toBeUndefined();
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    await act(async () => {
      setValue.call(input, "qwen");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(input.value).toBe("qwen");

    await act(async () => { host.querySelector('button[aria-label="EmptyState.clearSearch"]').click(); });
    expect(input.value).toBe("");
    expect(document.activeElement).toBe(input);
  });
});

describe("AiMonitoringPage 明細分頁載入與聚焦", () => {
  test("模型分頁在總覽與執行狀態還沒到時顯示載入中，不先說成沒有模型用量資料", async () => {
    const overviewDeferred = deferred();
    const runtimeDeferred = deferred();
    mocks.overview.mockReturnValue(overviewDeferred.promise);
    mocks.runtime.mockReturnValue(runtimeDeferred.promise);

    await renderPage();
    await flush();

    expect(host.textContent).not.toContain("AiMonitoringPage.emptyModelBreakdown");
    expect(detailTab("models").textContent).toContain("—");

    /* 明細三份先到時，其他分頁照常顯示，不被模型分頁的載入擋住 */
    await act(async () => { detailTab("proxy").click(); });
    await flush();
    expect(host.textContent).toContain("AiMonitoringPage.emptyCallsTitle");

    await act(async () => {
      overviewDeferred.resolve(overviewWith(1));
      runtimeDeferred.resolve({ gateway: { status: "available", readiness: true }, models: [], summary: {} });
    });
    await flush();
    await act(async () => { detailTab("models").click(); });
    /* 兩份都到齊之後，真的沒有模型才顯示空狀態 */
    expect(host.textContent).toContain("AiMonitoringPage.emptyModelBreakdown");
  });

  test("點過告警捲到明細區後，換分頁或狀態篩選不再重捲", async () => {
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    const originalRequestAnimationFrame = window.requestAnimationFrame;
    const originalCancelAnimationFrame = window.cancelAnimationFrame;
    const scrollIntoView = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoView;
    window.requestAnimationFrame = (callback) => { callback(); return 1; };
    window.cancelAnimationFrame = () => {};
    try {
      mocks.overview.mockResolvedValue(overviewWith(1));
      mocks.runtime.mockRejectedValue(new Error("gateway down"));

      await renderPage();
      await flush();
      const alertRow = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("AiMonitoringPage.attentionGatewayTitle"));
      expect(alertRow).toBeTruthy();
      await act(async () => { alertRow.click(); });
      expect(scrollIntoView).toHaveBeenCalledTimes(1);

      await act(async () => { detailTab("users").click(); });
      expect(scrollIntoView).toHaveBeenCalledTimes(1);

      await act(async () => { detailTab("proxy").click(); });
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      const errorFilter = host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]');
      await act(async () => { errorFilter.click(); });
      await flush();
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
    } finally {
      if (originalScrollIntoView === undefined) delete Element.prototype.scrollIntoView;
      else Element.prototype.scrollIntoView = originalScrollIntoView;
      window.requestAnimationFrame = originalRequestAnimationFrame;
      window.cancelAnimationFrame = originalCancelAnimationFrame;
    }
  });
});

describe("AiMonitoringPage 模型下鑽與指標卡", () => {
  test("只有平台內建功能用過的模型，點模型開 Template 分頁而不是金鑰 API 分頁", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(5),
      model_breakdown: [{ model_name: "template-only-model", total_calls: 5, total_tokens: 100, failed_calls: 0, error_rate: 0, avg_latency_ms: 100, proxy_calls: 0, template_calls: 5 }],
    });
    mocks.listTemplateCalls.mockResolvedValue({
      data: [{
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "templatecall1",
        user_email: "a@campus.edu.tw",
        model_name: "template-only-model",
        call_type: "chat",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      }],
      count: 1,
    });

    await renderPage();
    await flush();
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("template-only-model"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();

    expect(detailTab("template").getAttribute("aria-selected")).toBe("true");
    expect(mocks.listTemplateCalls.mock.calls.at(-1)[0]).toMatchObject({ modelName: "template-only-model" });
    expect(host.querySelector("tbody tr")).toBeTruthy();
  });

  test("只有內建功能用過、且不在最新 100 筆裡的模型，點模型仍開 Template 分頁並帶模型篩選", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(30),
      model_breakdown: [
        { model_name: "rare", total_calls: 30, total_tokens: 300, failed_calls: 0, error_rate: 0, avg_latency_ms: 100, proxy_calls: 0, template_calls: 30 },
        { model_name: "busy-model", total_calls: 100, total_tokens: 1000, failed_calls: 0, error_rate: 0, avg_latency_ms: 100, proxy_calls: 100, template_calls: 0 },
      ],
    });
    const otherProxyRow = {
      id: 1,
      created_at: "2026-11-17T06:30:00Z",
      request_id: "otherproxycall1",
      user_email: "a@campus.edu.tw",
      model_name: "busy-model",
      request_type: "chat_completion",
      input_tokens: 10,
      output_tokens: 5,
      request_duration_ms: 100,
      first_token_ms: 10,
      e2e_output_tokens_per_second: 10,
      usage_reported: true,
      status: "success",
    };
    const otherTemplateRow = {
      id: 2,
      created_at: "2026-11-17T06:30:00Z",
      request_id: "othertemplatecall1",
      user_email: "a@campus.edu.tw",
      model_name: "busy-model",
      call_type: "chat",
      input_tokens: 10,
      output_tokens: 5,
      request_duration_ms: 100,
      first_token_ms: 10,
      e2e_output_tokens_per_second: 10,
      usage_reported: true,
      status: "success",
    };
    const rareTemplateRow = { ...otherTemplateRow, id: 3, request_id: "raretmplcall1", model_name: "rare" };
    /* 最新 100 筆都不含 rare：只有帶 modelName 篩選後，Template 才回得出 rare 的紀錄 */
    mocks.listProxyCalls.mockImplementation((params) => Promise.resolve(
      params?.modelName === "rare" ? { data: [], count: 0 } : { data: [otherProxyRow], count: 1 },
    ));
    mocks.listTemplateCalls.mockImplementation((params) => Promise.resolve(
      params?.modelName === "rare" ? { data: [rareTemplateRow], count: 1 } : { data: [otherTemplateRow], count: 1 },
    ));

    await renderPage();
    await flush();
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("rare"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();

    expect(detailTab("template").getAttribute("aria-selected")).toBe("true");
    expect(mocks.listTemplateCalls.mock.calls.at(-1)[0]).toMatchObject({ modelName: "rare" });
    expect(host.querySelector("tbody tr")).toBeTruthy();
    /* Request ID 在表格只顯示前 8 字元，rare 的列會顯示 raretmpl */
    expect(host.textContent).toContain("raretmpl");
  });

  test("金鑰 API 用過的模型，點模型開金鑰 API 分頁", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(5),
      model_breakdown: [{ model_name: "proxy-model", total_calls: 5, total_tokens: 100, failed_calls: 0, error_rate: 0, avg_latency_ms: 100, proxy_calls: 5, template_calls: 0 }],
    });
    mocks.listProxyCalls.mockResolvedValue({
      data: [{
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "proxycall1",
        user_email: "a@campus.edu.tw",
        model_name: "proxy-model",
        request_type: "chat_completion",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      }],
      count: 1,
    });

    await renderPage();
    await flush();
    const modelButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("proxy-model"));
    expect(modelButton).toBeTruthy();
    await act(async () => { modelButton.click(); });
    await flush();

    expect(detailTab("proxy").getAttribute("aria-selected")).toBe("true");
  });

  test("沒有前期比較值時，指標卡說明文字不套正向成功色", async () => {
    mocks.overview.mockResolvedValue(overviewWith(10));

    await renderPage();
    await flush();

    const details = [...host.querySelectorAll("span")].filter((el) => el.textContent === "AiMonitoringPage.previousPeriod");
    expect(details).toHaveLength(2);
    details.forEach((el) => expect(String(el.className)).not.toMatch(/metricDetail_(positive|neutral|danger)/));
  });

  test("有比較值時，指標卡依增減套上對應顏色", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(10),
      comparison: { total_calls_percent: 12, error_rate_delta: 0.5 },
    });

    await renderPage();
    await flush();

    const byText = (text) => [...host.querySelectorAll("span")].find((el) => el.textContent === text);
    expect(String(byText("+12%").className)).toContain("metricDetail_neutral");
    expect(String(byText("+0.5pp").className)).toContain("metricDetail_danger");
  });
});

describe("AiMonitoringPage 狀態篩選只屬於金鑰 API 分頁", () => {
  test("金鑰 API 選的狀態篩選換到 Template 分頁後不外漏，Template 顯示全部紀錄", async () => {
    const templateCallsData = [
      {
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "successcall1",
        user_full_name: "王小明",
        user_email: "ok@campus.edu.tw",
        model_name: "Qwen/Qwen2.5-7B",
        call_type: "chat",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      },
      {
        id: 2,
        created_at: "2026-11-17T07:30:00Z",
        request_id: "errorcall1",
        user_full_name: "王小明",
        user_email: "bad@campus.edu.tw",
        model_name: "Qwen/Qwen2.5-7B",
        call_type: "chat",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: false,
        status: "error",
        error_message: "upstream_http_503",
      },
    ];
    mocks.overview.mockResolvedValue(overviewWith(1));
    /* 模擬後端：帶 status 時只回該狀態的紀錄 */
    mocks.listTemplateCalls.mockImplementation((params) => {
      const data = params?.status ? templateCallsData.filter((call) => call.status === params.status) : templateCallsData;
      return Promise.resolve({ data, count: data.length });
    });

    await renderPage();
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    const errorFilter = host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]');
    await act(async () => { errorFilter.click(); });
    await flush();
    expect(mocks.listTemplateCalls.mock.calls.at(-1)[0]).not.toHaveProperty("status");

    await act(async () => { detailTab("template").click(); });
    await flush();

    expect(host.querySelectorAll("tbody tr")).toHaveLength(2);
    expect(host.textContent).toContain("ok@campus.edu.tw");
    expect(host.textContent).toContain("bad@campus.edu.tw");
  });
});

describe("AiMonitoringPage 窄版收欄", () => {
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const cells = () => [...host.querySelectorAll("tbody td")].map((td) => td.textContent);

  /* happy-dom 沒有版面：指定表格區（直接包著 <table> 的 .tableWrap）的寬度，useTableFit 才會收欄 */
  function setTableWidth(width) {
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { return this.firstElementChild?.tagName === "TABLE" ? width : 0; },
    });
  }

  afterEach(() => {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
    else delete HTMLElement.prototype.clientWidth;
  });

  async function openTab(value) {
    const tab = detailTab(value);
    await act(async () => { tab.click(); });
    await flush();
  }

  beforeEach(() => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(12),
      model_breakdown: [{ model_name: "Qwen/Qwen2.5-7B", total_calls: 12, total_tokens: 3400, failed_calls: 1, error_rate: 8.3, avg_latency_ms: 900 }],
    });
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "Qwen/Qwen2.5-7B", status: "online", healthy_deployments: 2, unhealthy_deployments: 0 }],
      summary: {},
    });
    mocks.listProxyCalls.mockResolvedValue({
      data: [{
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "7443be10aaaa",
        user_full_name: "王小明",
        user_email: "a@campus.edu.tw",
        model_name: "Qwen/Qwen2.5-7B",
        request_type: "chat_completion",
        input_tokens: 1200,
        output_tokens: 345,
        request_duration_ms: 1200,
        first_token_ms: 350,
        e2e_output_tokens_per_second: 12.35,
        usage_reported: true,
        status: "success",
      }],
      count: 1,
    });
    mocks.listUsersUsage.mockResolvedValue({
      data: [{ user_id: "u1", user_full_name: "王小明", user_email: "a@campus.edu.tw", proxy_calls: 10, template_calls: 2, proxy_input_tokens: 1000, proxy_output_tokens: 500, avg_latency_ms: 800, error_rate: 5 }],
      count: 1,
    });
  });

  test("模型表在 1366 筆電（約 900px）只收部署狀態，接在 Runtime 狀態徽章底下", async () => {
    setTableWidth(900);
    await renderPage();
    await flush();

    expect(headers()).toEqual([
      "AiMonitoringPage.colModel", "AiMonitoringPage.colRuntimeStatus", "AiMonitoringPage.colCallCount",
      "AiMonitoringPage.colTokensTotal", "AiMonitoringPage.colFailRate", "AiMonitoringPage.colAvgLatency",
    ]);
    expect(cells()[1]).toContain("AiMonitoringPage.deploymentCount");
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("模型表在手機（約 400px）只剩模型與狀態，呼叫統計依欄位順序接在狀態底下", async () => {
    setTableWidth(400);
    await renderPage();
    await flush();

    expect(headers()).toEqual(["AiMonitoringPage.colModel", "AiMonitoringPage.colRuntimeStatus"]);
    const runtime = cells()[1];
    expect(runtime).toContain("AiMonitoringPage.modelStatus_online");
    expect(runtime).toContain("AiMonitoringPage.colCallCount 12");
    const order = ["colCallCount", "colTokensTotal 3.4K", "colFailRate 8.3%", "colAvgLatency 900ms"].map((key) => runtime.indexOf(`AiMonitoringPage.${key}`));
    expect(order.every((index) => index > -1)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("呼叫紀錄在 1440（約 960px）：Token 證據、輸出接在輸入底下，速度接在耗時底下，類型收進時間欄", async () => {
    setTableWidth(960);
    await renderPage();
    await flush();
    await openTab("proxy");

    expect(headers()).toEqual([
      "AiMonitoringPage.colTime", "AiMonitoringPage.colUser", "AiMonitoringPage.colModel",
      "AiMonitoringPage.colInput", "AiMonitoringPage.colDuration", "AiMonitoringPage.colStatus",
    ]);
    const [time, , , input, duration, status] = cells();
    expect(time).toContain("chat_completion");
    expect(input).toContain("1.2K");
    expect(input).toContain("AiMonitoringPage.colOutput 345");
    expect(input).toContain("success");
    expect(duration).toContain("AiMonitoringPage.colFirstToken 350ms");
    expect(duration).toContain("12.35 tok/s");
    expect(status).not.toContain("AiMonitoringPage.colInput");
  });

  test("呼叫紀錄在 1366 筆電（約 900px）：輸入也收起時，Token 一組整個搬到狀態底下", async () => {
    setTableWidth(900);
    await renderPage();
    await flush();
    await openTab("proxy");

    expect(headers()).not.toContain("AiMonitoringPage.colInput");
    const status = cells().at(-1);
    expect(status).toContain("AiMonitoringPage.colInput 1.2K · AiMonitoringPage.colOutput 345");
    expect(status.lastIndexOf("success")).toBeGreaterThan(status.indexOf("AiMonitoringPage.colOutput"));
  });

  test("呼叫紀錄在手機（約 400px）只剩時間與狀態：誰、呼叫什麼在時間底下，耗時與速度在狀態底下", async () => {
    setTableWidth(400);
    await renderPage();
    await flush();
    await openTab("proxy");

    expect(headers()).toEqual(["AiMonitoringPage.colTime", "AiMonitoringPage.colStatus"]);
    const [time, status] = cells();
    expect(time).toContain("7443be10");
    expect(time).toContain("王小明 · a@campus.edu.tw");
    expect(time).toContain("Qwen/Qwen2.5-7B");
    const order = ["AiMonitoringPage.colInput", "AiMonitoringPage.colDuration 1.2s", "AiMonitoringPage.colFirstToken 350ms", "12.35 tok/s"].map((text) => status.indexOf(text));
    expect(order.every((index) => index > -1)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("使用者表在手機（約 400px）只剩使用者與呼叫次數，Tokens、延遲、失敗率接在呼叫次數底下", async () => {
    setTableWidth(400);
    await renderPage();
    await flush();
    await openTab("users");

    expect(headers()).toEqual(["AiMonitoringPage.colUser", "AiMonitoringPage.colCallCount"]);
    const calls = cells()[1];
    expect(calls).toContain("12");
    const order = ["colTokensTotal 1.5K", "colAvgLatency 800ms", "colFailRate 5%"].map((key) => calls.indexOf(`AiMonitoringPage.${key}`));
    expect(order.every((index) => index > -1)).toBe(true);
    expect(order).toEqual([...order].sort((a, b) => a - b));
  });

  test("使用者表在 1366 筆電（約 900px）不用收欄", async () => {
    setTableWidth(900);
    await renderPage();
    await flush();
    await openTab("users");

    expect(headers()).toHaveLength(5);
  });

  /* 手機（約 325px 的表格區；明細表包在卡片裡，再少約 34px）收到底仍放不下：一列一張卡片，
     卡片只放認得出是哪一列＋狀態＋一項關鍵數字，其餘點卡片原地展開（三張表都沒有詳細頁） */
  describe("手機（約 290px）改成卡片", () => {
    const regularCells = () => [...host.querySelector("tbody tr").children].filter((cell) => !cell.hasAttribute("data-card-part"));
    const detailLabels = () => [...host.querySelectorAll("[data-card-part='details'] dt")].map((dt) => dt.textContent);
    const detailValues = () => [...host.querySelectorAll("[data-card-part='details'] dd")].map((dd) => dd.textContent);

    test("模型卡片：模型＋呼叫次數、Runtime 徽章；部署狀態與其他統計點卡片展開", async () => {
      setTableWidth(290);
      await renderPage();
      await flush();

      expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
      const [model, runtime, ...rest] = regularCells();
      expect(rest).toHaveLength(0);
      expect(model.textContent).toContain("Qwen2.5-7B");
      expect(model.textContent).toContain("AiMonitoringPage.colCallCount 12");
      expect(model.textContent).not.toContain("AiMonitoringPage.colTokensTotal");
      expect(runtime.textContent).toContain("AiMonitoringPage.modelStatus_online");
      expect(runtime.textContent).not.toContain("AiMonitoringPage.deploymentCount");
      expect(runtime.textContent).not.toContain("AiMonitoringPage.colCallCount");

      /* 點徽章（不是按鈕）＝點卡片；模型名稱是看呼叫紀錄的按鈕，點它不展開 */
      await act(async () => { runtime.click(); });
      expect(detailLabels()).toEqual([
        "AiMonitoringPage.colDeployments", "AiMonitoringPage.colTokensTotal",
        "AiMonitoringPage.colFailRate", "AiMonitoringPage.colAvgLatency",
      ]);
      expect(detailValues()).toEqual(["AiMonitoringPage.deploymentCount", "3.4K", "8.3%", "900ms"]);
    });

    test("呼叫紀錄卡片：時間、Request ID、使用者、狀態；模型、類型、Token、耗時與速度點卡片展開", async () => {
      setTableWidth(290);
      await renderPage();
      await flush();
      await openTab("proxy");

      expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
      const [time, status, ...rest] = regularCells();
      expect(rest).toHaveLength(0);
      expect(time.textContent).toContain("7443be10");
      expect(time.textContent).toContain("王小明 · a@campus.edu.tw");
      expect(time.textContent).not.toContain("Qwen/Qwen2.5-7B");
      expect(time.textContent).not.toContain("chat_completion");
      expect(status.textContent).not.toContain("AiMonitoringPage.colInput");
      expect(status.textContent).not.toContain("AiMonitoringPage.colDuration");

      await act(async () => { time.click(); });
      expect(detailLabels()).toEqual([
        "AiMonitoringPage.colModel", "AiMonitoringPage.colType", "AiMonitoringPage.colInput", "AiMonitoringPage.colOutput",
        "AiMonitoringPage.colDuration", "AiMonitoringPage.colFirstToken", "AiMonitoringPage.colOutputRate",
        "AiMonitoringPage.colUsageEvidence",
      ]);
      const values = detailValues();
      expect(values[0]).toBe("Qwen/Qwen2.5-7B");
      expect(values[1]).toContain("chat_completion");
      /* 展開區裡每項各自一行：輸入底下不再接輸出與 Token 證據、耗時底下不再接速度 */
      expect(values[2]).toBe("1.2K");
      expect(values[3]).toBe("345");
      expect(values[4]).toBe("1.2s");
      expect(values[7]).toContain("success");
    });

    test("使用者卡片：使用者（姓名、Email）、右邊「呼叫次數 12」；Tokens、延遲、失敗率點卡片展開", async () => {
      setTableWidth(290);
      await renderPage();
      await flush();
      await openTab("users");

      expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
      const [user, calls, ...rest] = regularCells();
      expect(rest).toHaveLength(0);
      expect(user.textContent).toContain("王小明");
      expect(user.textContent).toContain("a@campus.edu.tw");
      expect(calls.textContent).toBe("AiMonitoringPage.colCallCount 12");

      await act(async () => { user.click(); });
      expect(detailLabels()).toEqual(["AiMonitoringPage.colTokensTotal", "AiMonitoringPage.colAvgLatency", "AiMonitoringPage.colFailRate"]);
      expect(detailValues()).toEqual(["1.5K", "800ms", "5%"]);
    });
  });
});

describe("AiMonitoringPage 明細只列最新 100 筆", () => {
  test("總筆數大於載入列數時標明只列最新幾筆", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.listProxyCalls.mockResolvedValue({
      data: [{
        id: 1,
        created_at: "2026-11-17T06:30:00Z",
        request_id: "onlycall1",
        user_email: "a@campus.edu.tw",
        model_name: "Qwen/Qwen2.5-7B",
        request_type: "chat_completion",
        input_tokens: 10,
        output_tokens: 5,
        request_duration_ms: 100,
        first_token_ms: 10,
        e2e_output_tokens_per_second: 10,
        usage_reported: true,
        status: "success",
      }],
      count: 5000,
    });

    await renderPage();
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    await flush();

    expect(host.textContent).toContain("AiMonitoringPage.latestOnlyNotice");
  });

  test("總筆數等於載入列數時不顯示只列最新幾筆的說明", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));

    await renderPage();
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    await flush();

    expect(host.textContent).not.toContain("AiMonitoringPage.latestOnlyNotice");
  });
});

describe("AiMonitoringPage 匯出", () => {
  test("失敗篩選匯出時送 failed，包含已取消的呼叫", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.exportCsv.mockResolvedValue(new Blob(["id,model_name"]));
    await renderPage();
    await flush();
    await act(async () => { detailTab("proxy").click(); });
    await act(async () => {
      host.querySelector('[data-group="AiMonitoringPage.statusFilterLabel"] [data-value="error"]').click();
    });
    await flush();

    await act(async () => { host.querySelector('[data-guide="ai-monitoring-export"]').click(); });

    expect(mocks.exportCsv.mock.calls.at(-1)[0]).toMatchObject({ status: "failed" });
  });

  test("匯出鈕以目前區間下載 CSV 並提示成功", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.exportCsv.mockResolvedValue(new Blob(["id,model_name"]));
    await renderPage();
    await flush();

    const button = host.querySelector('[data-guide="ai-monitoring-export"]');
    expect(button).not.toBeNull();
    await act(async () => { button.click(); });

    expect(mocks.exportCsv).toHaveBeenCalledTimes(1);
    const params = mocks.exportCsv.mock.calls[0][0];
    expect(params.source).toBe("all");
    expect(params.startDate).toBeTruthy();
    expect(params.endDate).toBeTruthy();
    expect(params.status).toBeUndefined();
    expect(mocks.downloadBlob).toHaveBeenCalledWith(
      expect.any(Blob),
      expect.stringMatching(/^skylab-ai-usage-\d{4}-\d{2}-\d{2}\.csv$/),
    );
    expect(mocks.toast.success).toHaveBeenCalledWith("AiMonitoringPage.toastExported");
  });

  test("匯出失敗顯示錯誤提示且不下載", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.exportCsv.mockRejectedValue({ message: "boom" });
    await renderPage();
    await flush();

    await act(async () => { host.querySelector('[data-guide="ai-monitoring-export"]').click(); });

    expect(mocks.toast.error).toHaveBeenCalledWith("boom");
    expect(mocks.downloadBlob).not.toHaveBeenCalled();
  });

  test("匯出失敗後按鈕恢復可用，可以再次匯出", async () => {
    mocks.overview.mockResolvedValue(overviewWith(1));
    mocks.exportCsv.mockRejectedValueOnce({ message: "boom" });
    await renderPage();
    await flush();

    const button = host.querySelector('[data-guide="ai-monitoring-export"]');
    await act(async () => { button.click(); });

    expect(button.disabled).toBe(false);
    expect(button.textContent).toContain("AiMonitoringPage.exportCsv");
    expect(button.textContent).not.toContain("AiMonitoringPage.exporting");

    mocks.exportCsv.mockResolvedValue(new Blob(["id,model_name"]));
    await act(async () => { button.click(); });

    expect(mocks.exportCsv).toHaveBeenCalledTimes(2);
    expect(mocks.toast.success).toHaveBeenCalledWith("AiMonitoringPage.toastExported");
    expect(button.disabled).toBe(false);
  });
});

describe("AiMonitoringPage React Compiler", () => {
  test("AiMonitoringPage 可被 React Compiler 編譯，不被整個略過", async () => {
    const fs = await import("node:fs");
    const path = await import("node:path");
    const { fileURLToPath } = await import("node:url");
    const babelModule = await import("@babel/core");
    const compilerModule = await import("babel-plugin-react-compiler");
    const transformSync = babelModule.transformSync ?? babelModule.default?.transformSync;
    const reactCompiler = compilerModule.default ?? compilerModule;
    const sourcePath = path.join(path.dirname(fileURLToPath(import.meta.url)), "AiMonitoringPage.jsx");
    const events = [];
    const logger = { logEvent: (_filename, event) => { events.push(event); } };
    transformSync(fs.readFileSync(sourcePath, "utf8"), {
      filename: "AiMonitoringPage.jsx",
      plugins: [[reactCompiler, { logger }]],
      parserOpts: { plugins: ["jsx"] },
      configFile: false,
      babelrc: false,
    });
    expect(events.some((event) => event.kind === "CompileSuccess" && event.fnName === "AiMonitoringPage")).toBe(true);
  }, 30_000);
});

describe("AiMonitoringPage 部署狀態不可用", () => {
  test("/health 探測失敗時部署欄顯示無法取得，而不是 0", async () => {
    mocks.overview.mockResolvedValue({
      ...overviewWith(12),
      model_breakdown: [{ model_name: "Qwen/Qwen2.5-7B", total_calls: 12, total_tokens: 3400, failed_calls: 1, error_rate: 8.3, avg_latency_ms: 900 }],
    });
    mocks.runtime.mockResolvedValue({
      gateway: { status: "available", readiness: true },
      models: [{ name: "Qwen/Qwen2.5-7B", status: "unknown", healthy_deployments: 0, unhealthy_deployments: 0 }],
      summary: {},
      deployment_health_available: false,
    });
    await renderPage();
    await flush();

    expect(host.textContent).toContain("AiMonitoringPage.deploymentUnavailable");
    expect(host.textContent).not.toContain("AiMonitoringPage.deploymentCount");
  });
});
