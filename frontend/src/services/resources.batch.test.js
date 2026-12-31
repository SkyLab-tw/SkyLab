/**
 * resources.batch.test.js
 * 驗證分批批次操作：整班一次送會超過後端 100 台上限與代理逾時，
 * 必須拆成小批依序送，而且某一批失敗不能讓其餘批次停下。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import {
  BATCH_CHUNK_SIZE,
  batchOutcomeCounts,
  partitionBatchResults,
  PVE_TASK_TIMEOUT_MS,
  SHUTDOWN_BATCH_CHUNK_SIZE,
  ResourcesService,
  withBatchUnknownNotice,
} from "./resources";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

function okFor(vmids) {
  return jsonRes(200, {
    total: vmids.length,
    succeeded: vmids.length,
    failed: 0,
    results: vmids.map((vmid) => ({ vmid, success: true, message: "ok" })),
  });
}

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn(async (_url, init) => okFor(JSON.parse(init.body).vmids));
  vi.stubGlobal("fetch", fetchMock);
});

const range = (count) => Array.from({ length: count }, (_, index) => 1000 + index);

describe("ResourcesService.batchActionInChunks", () => {
  test("整班 102 台拆成每批不超過上限的請求", async () => {
    const vmids = range(102);

    const result = await ResourcesService.batchActionInChunks(vmids, "start");

    const sent = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body));
    expect(sent).toHaveLength(Math.ceil(102 / BATCH_CHUNK_SIZE));
    expect(sent.every((body) => body.vmids.length <= BATCH_CHUNK_SIZE)).toBe(true);
    expect(sent.every((body) => body.action === "start")).toBe(true);
    expect(sent.flatMap((body) => body.vmids)).toEqual(vmids);
    expect(result).toMatchObject({ total: 102, succeeded: 102, failed: 0 });
  });

  test("關機預設一批一台，不用等整批在逾時內做完", async () => {
    expect(SHUTDOWN_BATCH_CHUNK_SIZE).toBe(1);

    const result = await ResourcesService.batchActionInChunks(range(3), "shutdown");

    const sent = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body));
    expect(sent).toHaveLength(3);
    expect(sent.every((body) => body.vmids.length === 1 && body.action === "shutdown")).toBe(
      true,
    );
    expect(result).toMatchObject({ total: 3, succeeded: 3, failed: 0 });
  });

  test("某一批請求失敗只算那批失敗，後面照送", async () => {
    fetchMock
      .mockImplementationOnce(async (_url, init) => okFor(JSON.parse(init.body).vmids))
      .mockImplementationOnce(async () => jsonRes(504, { detail: "timeout" }));

    const result = await ResourcesService.batchActionInChunks(range(25), "shutdown", { chunkSize: 10 });

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(result).toMatchObject({ total: 25, succeeded: 15, failed: 10 });
    expect(result.results.filter((item) => !item.success).map((item) => item.vmid)).toEqual(range(25).slice(10, 20));
  });

  test("batchAction 20 秒才回也不算逾時（後端逐台等 PVE 任務）", async () => {
    expect(PVE_TASK_TIMEOUT_MS).toBe(120_000);
    vi.useFakeTimers();
    try {
      fetchMock.mockImplementation((_url, init) => new Promise((resolve, reject) => {
        const timer = setTimeout(() => resolve(okFor(JSON.parse(init.body).vmids)), 20_000);
        init.signal.addEventListener("abort", () => {
          clearTimeout(timer);
          reject(new DOMException("aborted", "AbortError"));
        });
      }));

      const pending = ResourcesService.batchAction([1001, 1002], "start");
      pending.catch(() => {});
      await vi.advanceTimersByTimeAsync(20_000);

      await expect(pending).resolves.toMatchObject({ succeeded: 2, failed: 0 });
    } finally {
      vi.useRealTimers();
    }
  });

  test("某一批逾時標成結果未知，其餘批次照送", async () => {
    const batchAction = vi.spyOn(ResourcesService, "batchAction")
      .mockRejectedValueOnce({ status: 408, timeout: true, message: "請求逾時" })
      .mockResolvedValueOnce({
        total: 5,
        succeeded: 5,
        failed: 0,
        results: range(15).slice(10).map((vmid) => ({ vmid, success: true, message: "ok" })),
      });

    const result = await ResourcesService.batchActionInChunks(range(15), "start", { chunkSize: 10 });

    expect(batchAction).toHaveBeenCalledTimes(2);
    expect(result).toMatchObject({ total: 15, succeeded: 5, failed: 10, unknown: 10 });
    expect(result.results.slice(0, 10).every((item) => item.success === false && item.unknown === true)).toBe(true);
    expect(result.results.slice(10).every((item) => item.unknown === undefined)).toBe(true);
    batchAction.mockRestore();
  });

  test("partitionBatchResults 把成功、真正失敗與結果未知分開", () => {
    expect(partitionBatchResults([
      { vmid: 101, success: true },
      { vmid: 102, success: false, message: "時段已結束" },
      { vmid: 103, success: false, unknown: true, message: "請求逾時" },
      { vmid: 104, success: false },
    ])).toEqual({ succeeded: [101], failed: [102, 104], unknown: [103] });
  });

  test("batchOutcomeCounts 有逐台結果時不把結果未知算進失敗", () => {
    expect(batchOutcomeCounts({
      total: 3, succeeded: 1, failed: 2, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, message: "時段已結束" },
        { vmid: 103, success: false, unknown: true },
      ],
    })).toEqual({ succeeded: 1, failed: 1, unknown: 1 });
  });

  test("batchOutcomeCounts 沒有逐台結果時用 failed 扣掉 unknown", () => {
    expect(batchOutcomeCounts({ total: 3, succeeded: 1, failed: 2, unknown: 1, results: [] }))
      .toEqual({ succeeded: 1, failed: 1, unknown: 1 });
    expect(batchOutcomeCounts({ total: 2, succeeded: 2, failed: 0 }))
      .toEqual({ succeeded: 2, failed: 0, unknown: 0 });
  });

  test("withBatchUnknownNotice 沒有未知時回傳原提示，有未知時接上仍在處理的說明", () => {
    const t = (key, options) => (options?.count !== undefined ? `${key}:${options.count}` : key);
    expect(withBatchUnknownNotice(t, "基本提示", 0)).toBe("基本提示");
    const message = withBatchUnknownNotice(t, "基本提示", 2);
    expect(message).toContain("基本提示");
    expect(message).toContain("BatchResult.unknownStillProcessing:2");
  });

  test("每送完一批回報進度", async () => {
    const progress = [];

    await ResourcesService.batchActionInChunks(range(12), "start", {
      chunkSize: 5,
      onProgress: (value) => progress.push(value),
    });

    expect(progress).toEqual([
      { done: 5, total: 12 },
      { done: 10, total: 12 },
      { done: 12, total: 12 },
    ]);
  });
});
