// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "./testing";
import {
  batchProvisionKeys,
  useAllBatchProvisionQuery,
  useBatchProvisionCacheUpdater,
} from "./batchProvision";
import { flush } from "../testUtils";

const mocks = vi.hoisted(() => ({ listAll: vi.fn(), getRecurrencePreview: vi.fn() }));
vi.mock("../services/batchProvision", () => ({
  BatchProvisionService: { listAll: mocks.listAll, getRecurrencePreview: mocks.getRecurrencePreview },
}));

let host;
let root;
let seen;

/* useQuery 的結果是存取追蹤的：欄位要在 render 期間讀過，資料變了才會重繪 */
function ListProbe({ params }) {
  const query = useAllBatchProvisionQuery(params);
  const updater = useBatchProvisionCacheUpdater();
  seen = { data: query.data, isError: query.isError, updater };
  return null;
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("batchProvisionKeys", () => {
  test("list keys differ by params; preview keys stringify the job id", () => {
    expect(batchProvisionKeys.list({ limit: 200 })).not.toEqual(batchProvisionKeys.list({ status: "pending_review", limit: 200 }));
    expect(batchProvisionKeys.list()).toEqual(["batchProvision", "list", {}]);
    expect(batchProvisionKeys.recurrencePreview(7, 5)).toEqual(["batchProvision", "recurrencePreview", "7", 5]);
  });
});

describe("useAllBatchProvisionQuery", () => {
  test("passes params through and invalidate() refetches the list", async () => {
    mocks.listAll.mockResolvedValueOnce([{ id: "a" }]).mockResolvedValueOnce([{ id: "a" }, { id: "b" }]);
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<ListProbe params={{ status: "pending_review", limit: 200 }} />, client)); });
    await flush();

    expect(mocks.listAll).toHaveBeenCalledWith({ status: "pending_review", limit: 200 });
    expect(seen.data).toEqual([{ id: "a" }]);

    await act(async () => { await seen.updater.invalidate(); });
    await flush();
    expect(mocks.listAll).toHaveBeenCalledTimes(2);
    expect(seen.data).toEqual([{ id: "a" }, { id: "b" }]);
  });
});
