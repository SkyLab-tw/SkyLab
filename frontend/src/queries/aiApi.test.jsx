// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createQueryClient } from "./queryClient";
import { createTestQueryClient, withQueryClient } from "./testing";
import {
  aiApiKeys,
  useAiApiCacheUpdater,
  useAiCredentialQuery,
  useAllAiCredentialsQuery,
  useAvailableAiModelsQuery,
  useMyAiCredentialsQuery,
  useMyAiRequestsQuery,
  useMyAiUsageQuery,
  useMyAiUsageRecordsQuery,
} from "./aiApi";

const mocks = vi.hoisted(() => ({
  listMyRequests: vi.fn(),
  listMyCredentials: vi.fn(),
  getCredential: vi.fn(),
  listModels: vi.fn(),
  listAllCredentials: vi.fn(),
  getMyUsage: vi.fn(),
  getMyUsageRecords: vi.fn(),
}));
vi.mock("../services/aiApi", () => ({ AiApiService: mocks }));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

let host;
let root;
let client;
let seen;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function render(ui) {
  return act(async () => { root.render(withQueryClient(ui, client)); });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

/* useQuery 的結果是存取追蹤的：欄位要在 render 期間讀過，資料變了才會重繪（頁面本來就是這樣用） */
function MineProbe() {
  const requests = useMyAiRequestsQuery({ refetchInterval: false });
  const credentials = useMyAiCredentialsQuery({ refetchInterval: false });
  const cache = useAiApiCacheUpdater();
  seen = {
    requests: requests.data,
    credentials: credentials.data,
    credentialsError: credentials.isError,
    credentialsFetching: credentials.isFetching,
    cache,
  };
  return null;
}

function CredentialProbe({ id }) {
  const query = useAiCredentialQuery(id);
  const cache = useAiApiCacheUpdater();
  seen = { data: query.data, isError: query.isError, isPending: query.isPending, cache };
  return null;
}

function ModelsProbe({ enabled }) {
  const query = useAvailableAiModelsQuery({ enabled });
  seen = { data: query.data, isError: query.isError };
  return null;
}

describe("useAvailableAiModelsQuery", () => {
  test("stays idle while disabled, then loads the list with an abort signal", async () => {
    mocks.listModels.mockResolvedValue({ data: [{ id: "qwen3-32b" }], count: 1 });
    await render(<ModelsProbe enabled={false} />);
    await flush();
    expect(mocks.listModels).not.toHaveBeenCalled();

    await render(<ModelsProbe enabled />);
    await flush();
    expect(mocks.listModels).toHaveBeenCalledWith({ signal: expect.any(AbortSignal) });
    expect(seen.data).toEqual({ data: [{ id: "qwen3-32b" }], count: 1 });
  });

  test("reopening the tab within a minute reuses the cached list", async () => {
    /* 測試用的 client 不保留快取（gcTime 0）；這裡要驗的就是快取，改用正式的預設值 */
    client = createQueryClient();
    mocks.listModels.mockResolvedValue({ data: [{ id: "qwen3-32b" }], count: 1 });
    await render(<ModelsProbe enabled />);
    await flush();
    await render(<span />);
    await flush();

    /* 半分鐘後再開：全站預設 5 秒就算過期會重抓，模型清單要撐到一分鐘 */
    const later = Date.now() + 30_000;
    const clock = vi.spyOn(Date, "now").mockReturnValue(later);
    try {
      await render(<ModelsProbe enabled />);
      await flush();
    } finally {
      clock.mockRestore();
    }

    expect(mocks.listModels).toHaveBeenCalledTimes(1);
    expect(seen.data.data).toEqual([{ id: "qwen3-32b" }]);
    client.clear();
  });
});

describe("useAiCredentialQuery", () => {
  test("passes an abort signal and stays idle without an id", async () => {
    mocks.getCredential.mockResolvedValue({ id: "c1", api_key: "ccai_secret" });
    await render(<CredentialProbe id={null} />);
    await flush();
    expect(mocks.getCredential).not.toHaveBeenCalled();

    await render(<CredentialProbe id="c1" />);
    await flush();
    expect(mocks.getCredential).toHaveBeenCalledWith("c1", { signal: expect.any(AbortSignal) });
    expect(seen.data.api_key).toBe("ccai_secret");
  });

  test("cancelCredential aborts the request and a late key never reaches the cache", async () => {
    const pending = deferred();
    mocks.getCredential.mockReturnValueOnce(pending.promise);
    await render(<CredentialProbe id="c1" />);
    const { signal } = mocks.getCredential.mock.calls[0][1];

    await act(async () => { await seen.cache.cancelCredential("c1"); });
    expect(signal.aborted).toBe(true);
    await act(async () => { pending.resolve({ id: "c1", api_key: "ccai_late" }); });
    await flush();

    expect(seen.data).toBeUndefined();
    expect(client.getQueryData(aiApiKeys.credential("c1"))).toBeUndefined();
  });

  test("the full key is dropped from the cache once nobody is looking at it", async () => {
    mocks.getCredential.mockResolvedValue({ id: "c1", api_key: "ccai_secret" });
    await render(<CredentialProbe id="c1" />);
    await flush();
    expect(client.getQueryData(aiApiKeys.credential("c1"))).toBeDefined();

    await render(<span />);
    await flush();
    expect(client.getQueryCache().find({ queryKey: aiApiKeys.credential("c1") })).toBeUndefined();
  });
});

describe("useAiApiCacheUpdater", () => {
  const cred = (id) => ({ id, api_key_name: id });

  test("removeMyCredential drops the row and an in-flight refresh cannot bring it back", async () => {
    const refresh = deferred();
    mocks.listMyRequests.mockResolvedValue({ data: [] });
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [cred("a"), cred("b")], public_base_url: "https://x" })
      .mockReturnValueOnce(refresh.promise);
    await render(<MineProbe />);
    await flush();

    await act(async () => { client.refetchQueries({ queryKey: aiApiKeys.myCredentials }); });
    await act(async () => { await seen.cache.removeMyCredential("b"); });
    await flush();
    expect(seen.credentials).toEqual({ data: [cred("a")], public_base_url: "https://x" });

    await act(async () => { refresh.resolve({ data: [cred("a"), cred("b")] }); });
    await flush();
    expect(seen.credentials.data).toEqual([cred("a")]);
  });

  test("removeMyCredential before the first load is a no-op and does not cancel it", async () => {
    const first = deferred();
    mocks.listMyRequests.mockResolvedValue({ data: [] });
    mocks.listMyCredentials.mockReturnValueOnce(first.promise);
    await render(<MineProbe />);
    await act(async () => { await seen.cache.removeMyCredential("a"); });
    await act(async () => { first.resolve({ data: [cred("a")] }); });
    await flush();

    expect(seen.credentials.data).toEqual([cred("a")]);
  });

  test("invalidateMine({ throwOnError }) surfaces a failed refetch but keeps the cached rows", async () => {
    mocks.listMyRequests.mockResolvedValue({ data: [] });
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [cred("a")] })
      .mockRejectedValueOnce(new Error("refresh failed"))
      .mockRejectedValueOnce(new Error("quiet failure"));
    await render(<MineProbe />);
    await flush();

    let caught;
    await act(async () => { await seen.cache.invalidateMine({ throwOnError: true }).catch((e) => { caught = e; }); });
    expect(caught?.message).toBe("refresh failed");
    await flush();
    expect(seen.credentials.data).toEqual([cred("a")]);

    // 沒帶 throwOnError：失敗只留在查詢狀態，不丟出
    await act(async () => { await seen.cache.invalidateMine(); });
    await flush();
    expect(seen.credentialsError).toBe(true);
    expect(seen.credentials.data).toEqual([cred("a")]);
  });

  test("a refetch superseded by a newer one is not reported as a failure", async () => {
    const slow = deferred();
    mocks.listMyRequests.mockResolvedValue({ data: [] });
    mocks.listMyCredentials
      .mockResolvedValueOnce({ data: [cred("a")] })
      .mockReturnValueOnce(slow.promise)
      .mockResolvedValueOnce({ data: [cred("b")] });
    await render(<MineProbe />);
    await flush();

    let first;
    await act(async () => { first = seen.cache.invalidateMine({ throwOnError: true }); });
    await act(async () => { await seen.cache.invalidateMine({ throwOnError: true }); });
    await expect(first).resolves.toBeDefined();
    await flush();
    expect(seen.credentials.data).toEqual([cred("b")]);
  });
});

describe("useAllAiCredentialsQuery", () => {
  function AllProbe({ params }) {
    const query = useAllAiCredentialsQuery(params, { refetchInterval: false });
    seen = { data: query.data, isPlaceholderData: query.isPlaceholderData };
    return null;
  }

  test("changing filters keeps the previous page on screen until the new one arrives", async () => {
    const next = deferred();
    mocks.listAllCredentials
      .mockResolvedValueOnce({ data: [{ id: "active-1" }], count: 1 })
      .mockReturnValueOnce(next.promise);
    await render(<AllProbe params={{ status: "active", skip: 0, limit: 50 }} />);
    await flush();

    await render(<AllProbe params={{ status: "inactive", skip: 0, limit: 50 }} />);
    await flush();
    expect(mocks.listAllCredentials).toHaveBeenLastCalledWith({ status: "inactive", skip: 0, limit: 50 });
    expect(seen.isPlaceholderData).toBe(true);
    expect(seen.data.data).toEqual([{ id: "active-1" }]);

    await act(async () => { next.resolve({ data: [{ id: "inactive-1" }], count: 1 }); });
    await flush();
    expect(seen.isPlaceholderData).toBe(false);
    expect(seen.data.data).toEqual([{ id: "inactive-1" }]);
  });
});

describe("useMyAiUsageRecordsQuery", () => {
  function RecordsProbe({ params }) {
    const query = useMyAiUsageRecordsQuery(params);
    seen = { data: query.data, isPlaceholderData: query.isPlaceholderData };
    return null;
  }

  test("asks for the page by skip／limit; switching pages keeps the previous page on screen until the new one arrives", async () => {
    const first = { preset: "7d", skip: 0, limit: 2 };
    let resolveSecond;
    mocks.getMyUsageRecords
      .mockResolvedValueOnce({ data: [{ id: 1 }, { id: 2 }], count: 3 })
      .mockReturnValueOnce(new Promise((resolve) => { resolveSecond = resolve; }));
    await render(<RecordsProbe params={first} />);
    await flush();
    const firstCall = mocks.getMyUsageRecords.mock.calls.at(-1)[0];
    expect(firstCall).toMatchObject({ skip: 0, limit: 2 });
    expect(firstCall).not.toHaveProperty("preset");
    expect(Math.abs(new Date(firstCall.end_date) - new Date(firstCall.start_date) - 7 * 24 * 3600 * 1000))
      .toBeLessThan(60_000);
    expect(seen.data.data.map((item) => item.id)).toEqual([1, 2]);

    const second = { ...first, skip: 2 };
    await render(<RecordsProbe params={second} />);
    await flush();
    expect(mocks.getMyUsageRecords.mock.calls.at(-1)[0]).toMatchObject({ skip: 2, limit: 2 });
    /* 新頁還沒回來：沿用上一頁的資料，不閃回載入中 */
    expect(seen.isPlaceholderData).toBe(true);
    expect(seen.data.data.map((item) => item.id)).toEqual([1, 2]);

    await act(async () => { resolveSecond({ data: [{ id: 3 }], count: 3 }); });
    await flush();
    expect(seen.isPlaceholderData).toBe(false);
    expect(seen.data.data.map((item) => item.id)).toEqual([3]);
  });
});

describe("useMyAiUsageQuery", () => {
  function UsageProbe({ params }) {
    const query = useMyAiUsageQuery(params);
    seen = { data: query.data };
    return null;
  }

  test("converts preset to start_date／end_date at fetch time and recomputes it on refetch", async () => {
    mocks.getMyUsage.mockResolvedValue({ total_requests: 1 });
    await render(<UsageProbe params={{ preset: "30d" }} />);
    await flush();
    const firstCall = mocks.getMyUsage.mock.calls.at(-1)[0];
    expect(firstCall).not.toHaveProperty("preset");
    expect(Math.abs(new Date(firstCall.end_date) - new Date(firstCall.start_date) - 30 * 24 * 3600 * 1000))
      .toBeLessThan(60_000);
    expect(seen.data.total_requests).toBe(1);

    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
    await act(async () => { await client.refetchQueries({ queryKey: aiApiKeys.myUsage({ preset: "30d" }) }); });
    await flush();
    expect(mocks.getMyUsage).toHaveBeenCalledTimes(2);
    expect(mocks.getMyUsage.mock.calls[1][0].end_date > firstCall.end_date).toBe(true);
  });
});
