// @vitest-environment happy-dom
import { act } from "react";
import { useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "./testing";
import { useRecycleBinCacheUpdater, useRecycleBinQuery } from "./recycleBin";
import { flush, root, setupRoot } from "../testUtils";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
}));
vi.mock("../services/recycleBin", () => ({ RecycleBinService: mocks }));

const page = (items, extra = {}) => ({ items, retention_days: 30, can_see_all: false, ...extra });
const item = (kind, id) => ({ kind, id, name: `${kind}-${id}`, detail: null, trashed_at: "2026-12-08T14:20:00Z", expires_at: "2027-01-07T14:20:00Z" });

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
  otherFetch = vi.fn().mockResolvedValue(["t1"]);
  client = createTestQueryClient();
});

afterEach(() => {
  client.clear();
});

setupRoot();

describe("recycle bin queries", () => {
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
