// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "./testing";
import {
  resourcePollInterval,
  useAllResourcesQuery,
  useMyResourcesQuery,
  useResourceCacheUpdater,
} from "./resources";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listAll: vi.fn(),
  listMySessions: vi.fn(),
  listAllSessions: vi.fn(),
}));
vi.mock("../services/resources", () => ({
  ResourcesService: { list: mocks.list, listAll: mocks.listAll },
}));
vi.mock("../services/quickPractice", () => ({
  QuickPracticeService: { listMySessions: mocks.listMySessions, listAllSessions: mocks.listAllSessions },
}));

describe("resourcePollInterval", () => {
  test("polls fast while any machine is starting", () => {
    expect(resourcePollInterval({ resources: [{ status: "running" }] })).toBe(30_000);
    expect(resourcePollInterval({ resources: [{ status: "starting" }] })).toBe(5_000);
    expect(resourcePollInterval(undefined)).toBe(30_000);
  });

  test("開通中的佔位列 10 秒一次，同時有開機中的機器時仍以 5 秒為準", () => {
    expect(resourcePollInterval({ resources: [{ status: "provisioning", is_placeholder: true }] })).toBe(10_000);
    expect(resourcePollInterval({ resources: [{ status: "provisioning" }, { status: "starting" }] })).toBe(5_000);
  });
});

let host;
let root;
let seen;

/* useQuery 的結果是存取追蹤的：欄位要在 render 期間讀過，資料變了才會重繪（頁面本來就是這樣用） */
function Probe() {
  const query = useMyResourcesQuery();
  const updater = useResourceCacheUpdater();
  seen = { data: query.data, isError: query.isError, fetchStatus: query.fetchStatus, refetch: query.refetch, updater };
  return null;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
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

function AllProbe() {
  const query = useAllResourcesQuery();
  seen = { data: query.data, isError: query.isError, refetch: query.refetch };
  return null;
}

describe("useMyResourcesQuery", () => {
  test("bundles machines and quick-practice sessions; a first-load session failure yields an empty list with the failure flagged", async () => {
    mocks.list.mockResolvedValue([{ vmid: 101, status: "running" }]);
    mocks.listMySessions.mockRejectedValue(new Error("503"));
    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await flush();

    expect(seen.data).toEqual({
      resources: [{ vmid: 101, status: "running" }],
      sessions: [],
      sessionsFailed: true,
    });
    expect(seen.isError).toBe(false);
  });

  test("a background refresh whose session load fails keeps the previously loaded sessions", async () => {
    mocks.list
      .mockResolvedValueOnce([{ vmid: 101, status: "stopped" }])
      .mockResolvedValueOnce([{ vmid: 101, status: "running" }]);
    mocks.listMySessions
      .mockResolvedValueOnce([{ id: "s1", status: "active" }])
      .mockRejectedValueOnce(new Error("503"));
    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await flush();
    expect(seen.data).toEqual({
      resources: [{ vmid: 101, status: "stopped" }],
      sessions: [{ id: "s1", status: "active" }],
      sessionsFailed: false,
    });

    await act(async () => { await seen.refetch(); });
    await flush();

    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);
    expect(seen.data.sessions).toEqual([{ id: "s1", status: "active" }]);
    expect(seen.data.sessionsFailed).toBe(true);
    expect(seen.isError).toBe(false);
  });

  test("update()/remove() patch the cached list without refetching", async () => {
    mocks.list.mockResolvedValue([{ vmid: 101, status: "stopped" }, { vmid: 102, status: "stopped" }]);
    mocks.listMySessions.mockResolvedValue([]);
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();

    await act(async () => { await seen.updater.update({ vmid: 101, status: "running" }); });
    await act(async () => { await seen.updater.remove(102); });
    await flush();

    expect(mocks.list).toHaveBeenCalledTimes(1);
    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);
  });

  test("an in-flight background refresh is cancelled so it cannot overwrite a local update", async () => {
    let resolveSecond;
    mocks.list
      .mockResolvedValueOnce([{ vmid: 101, status: "stopped" }])
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve; }));
    mocks.listMySessions.mockResolvedValue([]);
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();

    let refetching;
    await act(async () => { refetching = seen.refetch(); });
    expect(mocks.list).toHaveBeenCalledTimes(2);
    await act(async () => { await seen.updater.update({ vmid: 101, status: "running" }); });
    /* 取消後 refetch 的 promise 立刻結束，不等那個還沒回來的 API */
    await act(async () => { await refetching; });
    await flush();
    expect(seen.fetchStatus).toBe("idle");
    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);

    await act(async () => { resolveSecond([{ vmid: 101, status: "stopped" }]); });
    await flush();
    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);
  });

  test("cancelling an in-flight refresh while the session request is pending does not log an abort as an error", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.list
      .mockResolvedValueOnce([{ vmid: 101, status: "stopped" }])
      .mockImplementationOnce(() => new Promise(() => {}));
    mocks.listMySessions
      .mockResolvedValueOnce([])
      .mockImplementationOnce(
        ({ signal }) =>
          new Promise((_, reject) => {
            const abortError = Object.assign(new Error("The operation was aborted"), { name: "AbortError" });
            if (signal?.aborted) {
              reject(abortError);
              return;
            }
            signal?.addEventListener("abort", () => reject(abortError), { once: true });
          }),
      );
    const client = createTestQueryClient();
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    expect(seen.data.resources).toEqual([{ vmid: 101, status: "stopped" }]);

    let refetching;
    await act(async () => { refetching = seen.refetch(); });
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(mocks.listMySessions).toHaveBeenCalledTimes(2);
    await act(async () => { await seen.updater.update({ vmid: 101, status: "running" }); });
    await act(async () => { await refetching; });
    await flush();

    const loggedErrors = errorSpy.mock.calls;
    errorSpy.mockRestore();
    expect(loggedErrors).toHaveLength(0);
    expect(seen.fetchStatus).toBe("idle");
    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);
    expect(seen.data.sessions).toEqual([]);
  });

  test("unmounting while the session request is pending does not log an abort as an error", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.list.mockImplementationOnce(() => new Promise(() => {}));
    mocks.listMySessions.mockImplementationOnce(
      ({ signal }) =>
        new Promise((_, reject) => {
          const abortError = Object.assign(new Error("The operation was aborted"), { name: "AbortError" });
          if (signal?.aborted) {
            reject(abortError);
            return;
          }
          signal?.addEventListener("abort", () => reject(abortError), { once: true });
        }),
    );
    await act(async () => { root.render(withQueryClient(<Probe />)); });
    expect(mocks.listMySessions).toHaveBeenCalledTimes(1);
    act(() => { root.unmount(); });
    await flush();
    const loggedErrors = errorSpy.mock.calls;
    errorSpy.mockRestore();
    expect(loggedErrors).toHaveLength(0);
  });

  test("update() before the first load completes is a no-op and does not cancel the load", async () => {
    let resolveList;
    mocks.list.mockImplementationOnce(() => new Promise((resolve) => { resolveList = resolve; }));
    mocks.listMySessions.mockResolvedValue([]);
    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await act(async () => { await seen.updater.update({ vmid: 101, status: "running" }); });
    await act(async () => { resolveList([{ vmid: 101, status: "stopped" }]); });
    await flush();

    expect(seen.data.resources).toEqual([{ vmid: 101, status: "stopped" }]);
  });
});

describe("useAllResourcesQuery", () => {
  test("a background refresh whose session load fails keeps the previously loaded sessions", async () => {
    mocks.listAll
      .mockResolvedValueOnce([{ vmid: 101, status: "stopped" }])
      .mockResolvedValueOnce([{ vmid: 101, status: "running" }]);
    mocks.listAllSessions
      .mockResolvedValueOnce([{ id: "s1", status: "active" }])
      .mockRejectedValueOnce(new Error("503"));
    await act(async () => { root.render(withQueryClient(<AllProbe />)); });
    await flush();
    expect(seen.data.sessions).toEqual([{ id: "s1", status: "active" }]);

    await act(async () => { await seen.refetch(); });
    await flush();

    expect(seen.data.resources).toEqual([{ vmid: 101, status: "running" }]);
    expect(seen.data.sessions).toEqual([{ id: "s1", status: "active" }]);
    expect(seen.data.sessionsFailed).toBe(true);
    expect(seen.isError).toBe(false);
  });
});
