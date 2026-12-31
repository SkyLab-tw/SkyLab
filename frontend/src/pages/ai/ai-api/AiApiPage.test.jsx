// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { focusManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { aiApiKeys } from "../../../queries/aiApi";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import AiApiPage from "./AiApiPage";

const mocks = vi.hoisted(() => ({
  listMyCredentials: vi.fn(),
  listMyRequests: vi.fn(),
  getCredential: vi.fn(),
  getMyUsage: vi.fn(),
  getMyUsageRecords: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/aiApi", () => ({
  AiApiService: {
    listMyCredentials: mocks.listMyCredentials,
    listMyRequests: mocks.listMyRequests,
    getCredential: mocks.getCredential,
    getMyUsage: mocks.getMyUsage,
    getMyUsageRecords: mocks.getMyUsageRecords,
  },
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "student" } }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/RrdChart/RrdChart", () => ({
  default: ({ data = [], legend, niceScale, formatTick, formatValue }) => (
    <div
      data-testid="daily-chart"
      data-legend={String(Boolean(legend))}
      data-nice-scale={String(Boolean(niceScale))}
      data-tick={formatTick?.(40000)}
      data-value={formatValue?.(125405)}
    >
      {data.map((point) => point.time).join("|")}
    </div>
  ),
}));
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
        </button>
      ))}
    </div>
  ),
}));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function usage(total) {
  return { total_requests: total, total_input_tokens: 0, total_output_tokens: 0, by_model: {}, daily: [] };
}

let root;
let host;
let client;

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick 再等 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<AiApiPage />, client)); });
}

/* 原本由 useAutoRefresh 觸發的背景刷新，改成直接要求那份查詢重抓 */
function refetch(queryKey) {
  return act(async () => { client.refetchQueries({ queryKey }); });
}

beforeEach(() => {
  vi.resetAllMocks();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.listMyCredentials.mockResolvedValue({ data: [] });
  mocks.listMyRequests.mockResolvedValue({ data: [] });
  mocks.getMyUsageRecords.mockResolvedValue({ data: [], count: 0 });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  focusManager.setFocused(undefined);
});

describe("AiApiPage my usage", () => {
  test("a slow response for the previous range does not overwrite the new range", async () => {
    const first = deferred();
    const second = deferred();
    mocks.getMyUsage
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise);

    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();
    const sevenDays = host.querySelector('[data-group="AiApiPage.usageRangeLabel"] [data-value="7d"]');
    await act(async () => { sevenDays.click(); });
    await flush();
    expect(mocks.getMyUsage).toHaveBeenCalledTimes(2);

    await act(async () => { second.resolve(usage(9090)); });
    await flush();
    await act(async () => { first.resolve(usage(7777)); });
    await flush();

    expect(host.textContent).toContain("9090");
    expect(host.textContent).not.toContain("7777");
  });

  test("切回視窗時用量查詢用新的結束時間重抓，不再凍結在進分頁當下", async () => {
    mocks.getMyUsage.mockResolvedValue(usage(1));
    mocks.getMyUsageRecords.mockResolvedValue({ data: [], count: 0 });
    /* 與正式環境相同保留 refetchOnWindowFocus：切回視窗的重抓交給 TanStack */
    client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, refetchOnWindowFocus: true } });

    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();
    expect(mocks.getMyUsage).toHaveBeenCalledTimes(1);
    const firstEnd = mocks.getMyUsage.mock.calls[0][0].end_date;

    /* 讓時間往前走，再模擬切回視窗：結束時間要比第一次新 */
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    act(() => { focusManager.setFocused(false); });
    act(() => { focusManager.setFocused(true); });
    await flush();

    expect(mocks.getMyUsage).toHaveBeenCalledTimes(2);
    expect(mocks.getMyUsage.mock.calls[1][0].end_date > firstEnd).toBe(true);
  });

  test("切回視窗重抓失敗時保留已載入的用量，不閃成錯誤畫面", async () => {
    mocks.getMyUsage.mockResolvedValue(usage(77));
    mocks.getMyUsageRecords.mockResolvedValue({ data: [], count: 0 });
    client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, refetchOnWindowFocus: true } });

    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();
    expect(host.textContent).toContain("77");

    mocks.getMyUsage.mockRejectedValue(new Error("offline"));
    mocks.getMyUsageRecords.mockRejectedValue(new Error("offline"));
    act(() => { focusManager.setFocused(false); });
    act(() => { focusManager.setFocused(true); });
    await flush();

    expect(mocks.getMyUsage).toHaveBeenCalledTimes(2);
    expect(mocks.getMyUsageRecords).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("77");
    expect(host.textContent).not.toContain("Error.title");
  });

  test.each([
    ["queue_timeout", "AiApiPage.usageErrorQueueTimeout"],
    ["queue_full", "AiApiPage.usageErrorServerBusy"],
    ["request_timeout", "AiApiPage.usageErrorTimeout"],
    ["upstream_http_429", "AiApiPage.usageErrorRateLimited"],
    ["upstream_http_502", "AiApiPage.usageErrorUpstreamHttp"],
    ["upstream_unavailable", "AiApiPage.usageErrorUpstreamUnavailable"],
    ["client_disconnected", "AiApiPage.usageErrorClientDisconnected"],
    ["incomplete_stream", "AiApiPage.usageErrorUpstreamStream"],
  ])(
    "展開 %s 紀錄時顯示對應說明並附上原代碼，不直接印代碼",
    async (errorMessage, labelKey) => {
      mocks.getMyUsage.mockResolvedValue(usage(1));
      mocks.getMyUsageRecords.mockResolvedValue({
        data: [{
          id: "usage-err-1",
          route: "model",
          api_key_name: "課堂金鑰",
          api_key_prefix: "ccai_demo",
          model_name: "demo-model",
          call_type: "chat_completion",
          input_tokens: 3,
          output_tokens: 0,
          total_tokens: 3,
          request_duration_ms: 100,
          status: "error",
          error_message: errorMessage,
          created_at: "2026-09-25T09:09:00Z",
        }],
        count: 1,
      });

      await renderPage();
      await flush();
      const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
      await act(async () => { usageTab.click(); });
      await flush();
      const summary = host.querySelector('[data-guide="ai-usage-records"] [aria-expanded="false"]');
      await act(async () => { summary.click(); });

      const alert = host.querySelector('[data-guide="ai-usage-records"] [role="alert"]');
      expect(alert.textContent).toContain(labelKey);
      expect(alert.textContent).toContain(`(${errorMessage})`);
    },
  );

  test("展開未知錯誤紀錄時只顯示通用訊息，不原樣印出內部文字", async () => {
    mocks.getMyUsage.mockResolvedValue(usage(1));
    mocks.getMyUsageRecords.mockResolvedValue({
      data: [{
        id: "usage-err-2",
        route: "model",
        api_key_name: "課堂金鑰",
        api_key_prefix: "ccai_demo",
        model_name: "demo-model",
        call_type: "chat_completion",
        input_tokens: 3,
        output_tokens: 0,
        total_tokens: 3,
        request_duration_ms: 100,
        status: "error",
        error_message: "some internal exception text",
        created_at: "2026-09-25T09:09:00Z",
      }],
      count: 1,
    });

    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();
    const summary = host.querySelector('[data-guide="ai-usage-records"] [aria-expanded="false"]');
    await act(async () => { summary.click(); });

    const alert = host.querySelector('[data-guide="ai-usage-records"] [role="alert"]');
    expect(alert.textContent).toContain("AiApiPage.usageErrorGeneric");
    expect(alert.textContent).not.toContain("some internal exception text");
  });

  test.each([
    ["response", "AiApiPage.callTypeResponse"],
    ["completion", "AiApiPage.callTypeCompletion"],
    ["embedding", "AiApiPage.callTypeEmbedding"],
    ["decision", "AiApiPage.callTypeDecision"],
  ])(
    "a %s record shows its locale label instead of the raw call type",
    async (callType, labelKey) => {
      mocks.getMyUsage.mockResolvedValue(usage(1));
      mocks.getMyUsageRecords.mockResolvedValue({
        data: [{
          id: "usage-r1",
          route: "model",
          api_key_name: "課堂金鑰",
          api_key_prefix: "ccai_demo",
          model_name: "demo-model",
          call_type: callType,
          input_tokens: 3,
          output_tokens: 4,
          total_tokens: 7,
          request_duration_ms: 100,
          status: "success",
          error_message: null,
          created_at: "2026-09-25T09:09:00Z",
        }],
        count: 1,
      });

      await renderPage();
      await flush();
      const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
      await act(async () => { usageTab.click(); });
      await flush();
      const summary = host.querySelector('[data-guide="ai-usage-records"] [aria-expanded="false"]');
      await act(async () => { summary.click(); });

      const details = host.querySelector('[data-guide="ai-usage-records"]').textContent;
      expect(details).toContain("usage-r1");
      expect(details).toContain(labelKey);
      expect(details).not.toContain(callType);
    },
  );

  test("daily usage chart labels a date-only bucket with that calendar day", async () => {
    const previousTz = process.env.TZ;
    process.env.TZ = "America/New_York";
    try {
      mocks.getMyUsage.mockResolvedValue({
        ...usage(3),
        daily: [
          { date: "2026-10-10", input_tokens: 5, output_tokens: 1 },
          { date: "2026-10-11", input_tokens: 2, output_tokens: 3 },
        ],
      });
      await renderPage();
      await flush();
      const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
      await act(async () => { usageTab.click(); });
      await flush();

      // 當成 UTC 午夜解析的話，紐約會標成 10/9、10/10
      expect(host.querySelector('[data-testid="daily-chart"]').textContent).toBe("10/10|10/11");
    } finally {
      if (previousTz === undefined) delete process.env.TZ;
      else process.env.TZ = previousTz;
    }
  });

  test("逐日用量圖有圖例、刻度用 K 寫法且上限取整、滑過的數值不帶小數", async () => {
    mocks.getMyUsage.mockResolvedValue({
      ...usage(3),
      daily: [{ date: "2026-10-10", input_tokens: 125405, output_tokens: 40000 }],
    });
    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();

    const chart = host.querySelector('[data-testid="daily-chart"]');
    expect(chart.dataset.legend).toBe("true");
    expect(chart.dataset.niceScale).toBe("true");
    expect(chart.dataset.tick).toBe("40K");
    expect(chart.dataset.value).toBe("125,405");
  });

  describe("細項紀錄的分頁與「全部／成功／失敗」篩選", () => {
    const record = (id, status) => ({
      id,
      route: "model",
      api_key_name: "課堂金鑰",
      api_key_prefix: "ccai_demo",
      model_name: "demo-model",
      call_type: "chat_completion",
      input_tokens: 3,
      output_tokens: 4,
      total_tokens: 7,
      request_duration_ms: 100,
      status,
      error_message: status === "success" ? null : "upstream timeout",
      created_at: "2026-09-25T09:09:00Z",
    });
    const panel = () => host.querySelector('[data-guide="ai-usage-records"]');
    const filterButton = (value) => panel().querySelector(`[data-group="AiApiPage.recordFilterLabel"] [data-value="${value}"]`);
    const lastParams = () => mocks.getMyUsageRecords.mock.calls.at(-1)[0];

    async function openUsageTab() {
      await renderPage();
      await flush();
      const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
      await act(async () => { usageTab.click(); });
      await flush();
    }

    test("每頁 10 筆；切到成功或失敗帶 status 並回到第一頁，切回全部就不帶", async () => {
      mocks.getMyUsage.mockResolvedValue(usage(30));
      mocks.getMyUsageRecords.mockImplementation(async (params) => {
        if (params.status === "failed") return { data: [record("failed-1", "error")], count: 1 };
        if (params.status === "success") return { data: [record("ok-1", "success")], count: 29 };
        return { data: [record(`ok-${params.skip}`, "success")], count: 30 };
      });
      await openUsageTab();

      expect(lastParams()).toMatchObject({ skip: 0, limit: 10 });
      expect(lastParams()).not.toHaveProperty("status");
      expect(filterButton("all").getAttribute("aria-pressed")).toBe("true");
      /* 三段：全部、成功、失敗 */
      expect([...panel().querySelectorAll('[data-group="AiApiPage.recordFilterLabel"] button')].map((b) => b.dataset.value))
        .toEqual(["all", "success", "failed"]);

      /* 先翻到第 2 頁，再開篩選：要回到第一頁（skip 0） */
      const pageTwo = [...panel().querySelectorAll("button")].find((button) => button.textContent.trim() === "2");
      await act(async () => { pageTwo.click(); });
      await flush();
      expect(lastParams()).toMatchObject({ skip: 10, limit: 10 });

      await act(async () => { filterButton("failed").click(); });
      await flush();
      expect(lastParams()).toMatchObject({ skip: 0, limit: 10, status: "failed" });
      expect(panel().textContent).toContain("AiApiPage.recordStatusError");

      await act(async () => { filterButton("success").click(); });
      await flush();
      expect(lastParams()).toMatchObject({ skip: 0, limit: 10, status: "success" });
      expect(panel().textContent).not.toContain("AiApiPage.recordStatusError");

      await act(async () => { filterButton("all").click(); });
      await flush();
      expect(lastParams()).toMatchObject({ skip: 0, limit: 10 });
      expect(lastParams()).not.toHaveProperty("status");
    });

    test("篩不到時依篩選說結果，篩選還在、可以切回全部", async () => {
      mocks.getMyUsage.mockResolvedValue(usage(1));
      mocks.getMyUsageRecords.mockImplementation(async (params) => {
        if (params.status === "failed") return { data: [], count: 0 };
        if (params.status === "success") return { data: [], count: 0 };
        return { data: [record("ok-1", "success")], count: 1 };
      });
      await openUsageTab();

      await act(async () => { filterButton("success").click(); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.usageRecordsNoSuccess");
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsNoFailed");

      await act(async () => { filterButton("failed").click(); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.usageRecordsNoFailed");
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsNoSuccess");
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsEmpty");
      expect(filterButton("failed").getAttribute("aria-pressed")).toBe("true");

      await act(async () => { filterButton("all").click(); });
      await flush();
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsNoFailed");
      expect(panel().querySelector('[aria-expanded="false"]')).not.toBeNull();
    });

    test("這段期間完全沒有呼叫時不放篩選", async () => {
      mocks.getMyUsage.mockResolvedValue(usage(0));
      mocks.getMyUsageRecords.mockResolvedValue({ data: [], count: 0 });
      await openUsageTab();

      expect(panel().textContent).toContain("AiApiPage.usageRecordsEmpty");
      expect(panel().querySelector('[data-group="AiApiPage.recordFilterLabel"]')).toBeNull();
    });

    test("從失敗空清單切到成功時，新回應到達前不先說沒有成功呼叫，篩選保留", async () => {
      const pendingSuccess = deferred();
      mocks.getMyUsage.mockResolvedValue(usage(1));
      mocks.getMyUsageRecords.mockImplementation(async (params) => {
        if (params.status === "failed") return { data: [], count: 0 };
        if (params.status === "success") return pendingSuccess.promise;
        return { data: [record("ok-1", "success")], count: 1 };
      });
      await openUsageTab();

      await act(async () => { filterButton("failed").click(); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.usageRecordsNoFailed");

      await act(async () => { filterButton("success").click(); });
      await flush();
      /* 失敗的空清單只是佔位資料：還不能依新篩選下結論，也不能把篩選卸掉 */
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsNoSuccess");
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsEmpty");
      expect(filterButton("success")).not.toBeNull();
      expect(panel().querySelector('[role="status"]')).not.toBeNull();

      await act(async () => { pendingSuccess.resolve({ data: [record("ok-1", "success")], count: 1 }); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.recordStatusSuccess");
    });

    test("從失敗空清單切回全部時，新回應到達前不先說這段期間沒有呼叫，篩選保留", async () => {
      const pendingAll = deferred();
      mocks.getMyUsage.mockResolvedValue(usage(1));
      mocks.getMyUsageRecords
        .mockImplementationOnce(async () => ({ data: [record("ok-1", "success")], count: 1 }))
        .mockImplementationOnce(async () => ({ data: [], count: 0 }))
        .mockImplementation(() => pendingAll.promise);
      await openUsageTab();

      await act(async () => { filterButton("failed").click(); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.usageRecordsNoFailed");

      await act(async () => { filterButton("all").click(); });
      await flush();
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsEmpty");
      expect(panel().textContent).not.toContain("AiApiPage.usageRecordsNoFailed");
      expect(filterButton("all")).not.toBeNull();
      expect(panel().querySelector('[role="status"]')).not.toBeNull();

      await act(async () => { pendingAll.resolve({ data: [record("ok-1", "success")], count: 1 }); });
      await flush();
      expect(panel().textContent).toContain("AiApiPage.recordStatusSuccess");
    });
  });

  test("按模型統計：模型名稱帶 title（截斷時看得到全名），輸入、輸出前面有窄版才顯示的字樣", async () => {
    mocks.getMyUsage.mockResolvedValue({
      ...usage(249),
      by_model: { "gemma4-26b-a4b-it": { calls: 202, input_tokens: 380000, output_tokens: 101700 } },
    });
    await renderPage();
    await flush();
    const usageTab = host.querySelector('[role="tablist"][aria-label="AiApiPage.tabsAriaLabel"] [data-guide-tab="usage"]');
    await act(async () => { usageTab.click(); });
    await flush();

    const row = [...host.querySelectorAll('[data-guide="ai-route-usage"] [class*="usageBreakdownRow"]')]
      .find((el) => !String(el.className).includes("usageBreakdownHead"));
    const name = row.querySelector('[class*="usageBreakdownKey"]');
    expect(name.textContent).toBe("gemma4-26b-a4b-it");
    expect(name.getAttribute("title")).toBe("gemma4-26b-a4b-it");
    const stats = [...row.querySelectorAll('[class*="usageBreakdownStats"] > span')].map((el) => el.textContent.trim());
    expect(stats).toEqual([
      "AiApiPage.callCount",
      "AiApiPage.usageInputShort 380.0K",
      "AiApiPage.usageOutputShort 101.7K",
    ]);
    /* 標籤是獨立的 span，寬版用樣式藏起來，數字本身不變 */
    expect(row.querySelectorAll('[class*="usageBreakdownLabel"]')).toHaveLength(2);
  });
});

describe("AiApiPage keys and requests", () => {
  const credential = (id, name) => ({
    id,
    api_key_name: name,
    api_key_prefix: `ccai_${id}`,
    base_url: "https://api.example.edu",
    rate_limit: 20,
    created_at: "2026-09-01T00:00:00Z",
    expires_at: null,
    revoked_at: null,
  });
  const pendingRequest = { id: "req-1", status: "pending", api_key_name: "待審金鑰", created_at: "2026-09-01T00:00:00Z" };

  test("an older list response arriving after a newer one is ignored", async () => {
    const older = deferred();
    const newer = deferred();
    mocks.listMyRequests.mockResolvedValue({ data: [pendingRequest] });
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [credential("a", "金鑰甲"), credential("b", "金鑰乙")] })
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    await renderPage();
    await flush();
    expect(host.textContent).toContain("金鑰乙");

    /* 第二次重抓會取消還在路上的第一次，它晚回來的舊清單不會寫進快取 */
    await refetch(aiApiKeys.myCredentials);
    await refetch(aiApiKeys.myCredentials);
    expect(mocks.listMyCredentials).toHaveBeenCalledTimes(3);
    await act(async () => { newer.resolve({ data: [credential("a", "金鑰甲")] }); });
    await flush();
    await act(async () => { older.resolve({ data: [credential("a", "金鑰甲"), credential("b", "金鑰乙")] }); });
    await flush();

    expect(host.textContent).toContain("金鑰甲");
    expect(host.textContent).not.toContain("金鑰乙");
  });

  test("a stale pending snapshot does not make the approval toast fire twice", async () => {
    const older = deferred();
    const approved = { ...pendingRequest, status: "approved" };
    mocks.listMyCredentials.mockResolvedValue({ data: [] });
    mocks.listMyRequests
      .mockResolvedValueOnce({ data: [pendingRequest] })
      .mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce({ data: [approved] })
      .mockResolvedValue({ data: [approved, { ...pendingRequest, id: "req-2" }] });

    await renderPage();
    await flush();

    await refetch(aiApiKeys.myRequests);
    await refetch(aiApiKeys.myRequests);
    await flush();
    expect(mocks.toast.success).toHaveBeenCalledTimes(1);

    await act(async () => { older.resolve({ data: [pendingRequest] }); });
    await flush();
    await refetch(aiApiKeys.myRequests);
    await flush();
    expect(mocks.listMyRequests).toHaveBeenCalledTimes(4);

    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
  });

  test("an approval refetches my keys so the new key shows without another poll", async () => {
    const approved = { ...pendingRequest, status: "approved" };
    mocks.listMyRequests
      .mockResolvedValueOnce({ data: [pendingRequest] })
      .mockResolvedValue({ data: [approved] });
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [] })
      .mockResolvedValue({ data: [credential("new", "核准後的金鑰")] });

    await renderPage();
    await flush();

    /* 申請先回來已核准：待審數歸零後金鑰不再輪詢，要靠核准當下補抓 */
    await refetch(aiApiKeys.myRequests);
    await flush();
    await flush(); // 補抓在核准提醒的 effect 裡才送出，再等它回來

    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
    expect(mocks.listMyCredentials).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("核准後的金鑰");
  });

  test("金鑰在頁面開著時到期，不用重抓清單就改顯示已過期並移出使用中", async () => {
    const soon = { ...credential("soon", "即將到期"), expires_at: new Date(Date.now() + 60).toISOString() };
    mocks.listMyCredentials.mockResolvedValue({ data: [soon] });
    await renderPage();
    await flush();

    expect(host.querySelector("table").textContent).toContain("AiApiPage.credStatusActive");
    expect(host.textContent).not.toContain("AiApiPage.keysNoActiveTitle");

    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 130)); });
    await flush();

    /* 到期後只剩失效金鑰：使用中清單變空，不再重抓清單也應正確 */
    expect(mocks.listMyCredentials).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("AiApiPage.keysNoActiveTitle");
    expect(host.textContent).toContain("AiApiPage.showInactive");
  });

  test("清單在到期前重抓後仍依實際剩餘時間判定過期，不拖到頁面開著的時間之後", async () => {
    const soon = { ...credential("soon", "即將到期"), expires_at: new Date(Date.now() + 900).toISOString() };
    const renamed = { ...soon, api_key_name: "改名後" };
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [soon] })
      .mockResolvedValue({ data: [renamed] });
    await renderPage();
    await flush();
    expect(host.querySelector("table").textContent).toContain("AiApiPage.credStatusActive");

    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 600)); });
    await refetch(aiApiKeys.myCredentials);
    await flush();
    /* 重抓回來只是改名，到期還沒到，仍在使用中 */
    expect(host.textContent).toContain("改名後");
    expect(host.textContent).not.toContain("AiApiPage.keysNoActiveTitle");

    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 500)); });
    await flush();
    expect(host.textContent).toContain("AiApiPage.keysNoActiveTitle");
  });

  test("分頁回到前景時以當下時間重算狀態，睡眠期間錯過的到期不卡在使用中", async () => {
    const soon = { ...credential("soon", "即將到期"), expires_at: new Date(Date.now() + 900).toISOString() };
    mocks.listMyCredentials.mockResolvedValue({ data: [soon] });
    await renderPage();
    await flush();
    expect(host.querySelector("table").textContent).toContain("AiApiPage.credStatusActive");

    /* 模擬睡眠：實體計時器還沒到點，但當下時間已越過到期 */
    const realNow = Date.now();
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(realNow + 1000);
    try {
      Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
      await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
      await flush();
    } finally {
      nowSpy.mockRestore();
    }

    expect(host.textContent).toContain("AiApiPage.keysNoActiveTitle");
  });
});
