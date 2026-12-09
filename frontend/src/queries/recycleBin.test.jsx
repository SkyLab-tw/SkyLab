// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "./testing";
import { recycleBinKeys, useRecycleBinCacheUpdater, useRecycleBinQuery } from "./recycleBin";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
}));
vi.mock("../services/recycleBin", () => ({ RecycleBinService: mocks }));

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const page = (items, extra = {}) => ({ items, retention_days: 30, can_see_all: false, ...extra });
const item = (kind, id) => ({ kind, id, name: `${kind}-${id}`, detail: null, trashed_at: "2026-12-08T14:20:00Z", expires_at: "2027-01-07T14:20:00Z" });

let host;
let root;
let client;
let seen;
let otherFetch;

function Probe() {
  const bin = useRecycleBinQuery();
  /* 另一個功能頁的查詢：還原後要跟著變成過期 */
  const other = useQuery({ queryKey: ["templates", "list"], queryFn: otherFetch });
  seen = { bin: bin.data, other: other.data, cache: useRecycleBinCacheUpdater() };
  return null;
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  otherFetch = vi.fn().mockResolvedValue(["t1"]);
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
});

describe("recycle bin queries", () => {
  test("keys are frozen", () => {
    expect(Object.isFrozen(recycleBinKeys)).toBe(true);
  });

  test("the list keeps the whole response (items, retention and visibility)", async () => {
    mocks.list.mockResolvedValue(page([item("resource", "132")], { can_see_all: true }));
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    expect(seen.bin).toEqual(page([item("resource", "132")], { can_see_all: true }));
  });

  test("invalidate refetches only the recycle bin; invalidateEverything refetches other pages too", async () => {
    mocks.list
      .mockResolvedValueOnce(page([item("resource", "132")]))
      .mockResolvedValueOnce(page([]))
      .mockResolvedValueOnce(page([]));
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    expect(otherFetch).toHaveBeenCalledTimes(1);

    await act(async () => { await seen.cache.invalidate(); });
    await flush();
    expect(seen.bin.items).toEqual([]);
    expect(otherFetch).toHaveBeenCalledTimes(1);

    await act(async () => { await seen.cache.invalidateEverything(); });
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(3);
    expect(otherFetch).toHaveBeenCalledTimes(2);
  });
});
