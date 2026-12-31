// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { focusManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createQueryClient } from "./queryClient";
import { withQueryClient } from "./testing";
import { quotaKeys, useAiModelLimitsQuery, useGlobalQuotaQuery, useQuotaCacheUpdater, useQuotasQuery } from "./quotas";

const mocks = vi.hoisted(() => ({ list: vi.fn(), getGlobal: vi.fn(), getAiModelLimits: vi.fn() }));
vi.mock("../services/quotas", () => ({ QuotasService: mocks }));

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

let host;
let root;
let client;
let seen;

function Probe() {
  const list = useQuotasQuery();
  const global = useGlobalQuotaQuery();
  seen = { list: list.data, global: global.data, cache: useQuotaCacheUpdater() };
  return null;
}

beforeEach(async () => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([{ id: "q1" }]);
  mocks.getGlobal.mockResolvedValue({ max_cpu_cores: 8 });
  client = createQueryClient({ queries: { staleTime: 0, gcTime: 0 } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => { root.render(withQueryClient(<Probe />, client)); });
  await flush();
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  focusManager.setFocused(undefined);
});

describe("quota queries", () => {
  test("setGlobal stores the saved defaults without refetching", async () => {
    await act(async () => { await seen.cache.setGlobal({ max_cpu_cores: 16 }); });
    await flush();
    expect(seen.global).toEqual({ max_cpu_cores: 16 });
    expect(mocks.getGlobal).toHaveBeenCalledTimes(1);
  });

  test("setGlobal() cancels an in-flight refetch so a stale response cannot restore the old defaults", async () => {
    let resolveStale;
    mocks.getGlobal.mockImplementationOnce(() => new Promise((resolve) => { resolveStale = resolve; }));
    /* 存檔前就送出的重抓（例如個人配額存檔後整批 invalidate），回應讀到的是存檔前的舊值 */
    act(() => { client.refetchQueries({ queryKey: quotaKeys.global }); });
    await act(async () => { await seen.cache.setGlobal({ max_cpu_cores: 16 }); });
    await act(async () => { resolveStale({ max_cpu_cores: 8 }); });
    await flush();

    expect(mocks.getGlobal).toHaveBeenCalledTimes(2);
    expect(seen.global).toEqual({ max_cpu_cores: 16 });
  });

  test("setAiModelLimits() cancels an in-flight refetch so a stale response cannot restore the old limits", async () => {
    mocks.getAiModelLimits.mockResolvedValue([{ model: "m1", user_rpm: 10 }]);
    function LimitsProbe() {
      const q = useAiModelLimitsQuery();
      seen = { ...seen, limits: q.data, cache: useQuotaCacheUpdater() };
      return null;
    }
    await act(async () => { root.render(withQueryClient(<LimitsProbe />, client)); });
    await flush();
    expect(seen.limits).toEqual([{ model: "m1", user_rpm: 10 }]);

    let resolveStale;
    mocks.getAiModelLimits.mockImplementationOnce(() => new Promise((resolve) => { resolveStale = resolve; }));
    act(() => { client.refetchQueries({ queryKey: quotaKeys.aiModelLimits }); });
    await act(async () => { await seen.cache.setAiModelLimits([{ model: "m1", user_rpm: 20 }]); });
    await act(async () => { resolveStale([{ model: "m1", user_rpm: 10 }]); });
    await flush();

    expect(mocks.getAiModelLimits).toHaveBeenCalledTimes(2);
    expect(seen.limits).toEqual([{ model: "m1", user_rpm: 20 }]);
  });

  test("the global defaults form is not refetched on window focus, the overrides list is", async () => {
    act(() => { focusManager.setFocused(false); });
    act(() => { focusManager.setFocused(true); });
    await flush();
    expect(mocks.getGlobal).toHaveBeenCalledTimes(1);
    expect(mocks.list).toHaveBeenCalledTimes(2);
  });

  test("invalidate refetches the overrides and the global defaults", async () => {
    await act(async () => { await seen.cache.invalidate(); });
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(mocks.getGlobal).toHaveBeenCalledTimes(2);
  });
});
